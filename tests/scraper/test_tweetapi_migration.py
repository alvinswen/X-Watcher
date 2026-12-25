"""CHG-DSH-005 · TweetAPI 迁移的离线 fixture 测试。

覆盖 R04 §6.4 / R07 用例的 TC-DSH-005-001～022、025、026（24 条后端测试函数）。
Q-03 OWNER 已裁「按建议走」：保留 ``recharge_credits`` 字段名 + 显示口径取
``data.availableUnits``（不替 OWNER 选值之前未写 016/017/026）。
"""

from __future__ import annotations

import ast
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from returns.result import Failure, Success

from src.scraper.client import TwitterClient, TwitterClientError

BASE_URL = "https://api.tweetapi.com/tw-v2"


# ── 6 类 TweetAPI 响应 fixture builder ────────────────────────────────


def _author(user_id: str = "2001", username: str = "alpha", name: str = "Alpha"):
    return {"id": user_id, "username": username, "name": name}


def _media(
    key: str = "media-1",
    *,
    url: str = "https://example.test/media.jpg",
    thumbnail: str = "https://example.test/thumb.jpg",
):
    return {
        "key": key,
        "type": "photo",
        "url": url,
        "thumbnailUrl": thumbnail,
        "width": 1200,
        "height": 800,
        "altText": "alt text",
    }


def _tweetapi_tweet(
    tweet_id: str = "100",
    *,
    text: str = "hello",
    created_at: str = "2025-10-02T05:47:48.000Z",
    author: dict | None = None,
    **extra,
):
    return {
        "id": tweet_id,
        "text": text,
        "createdAt": created_at,
        "author": author or _author(),
        **extra,
    }


def _timeline_page(tweets, next_cursor: str | None = None):
    """用户时间线 / 搜索共用：``data`` + ``pagination.nextCursor``。"""
    payload: dict = {"data": list(tweets)}
    if next_cursor is not None:
        payload["pagination"] = {"nextCursor": next_cursor}
    return payload


def _search_page(tweets, next_cursor: str | None = None):
    """搜索响应：与时间线同为 ``data`` + ``pagination.nextCursor``。"""
    return _timeline_page(tweets, next_cursor)


def _by_username_payload(user_id: str = "1001", username: str = "alpha", **overrides):
    user = {
        "id": user_id,
        "username": username,
        "name": "Alpha",
        "avatar": "https://example.test/avatar.png",
        "banner": "https://example.test/banner.png",
        "bio": "Alpha bio",
        "location": "Earth",
        "followerCount": 123,
        "followingCount": 45,
        "tweetCount": 67,
        "favoritesCount": 89,
        "mediaCount": 12,
        "createdAt": "2020-01-02T03:04:05.000Z",
        "isBlueVerified": True,
        "verifiedType": "blue",
        "isAutomated": False,
        "possiblySensitive": False,
        "pinnedTweetIds": ["1"],
        "isUnavailable": False,
        "unavailableReason": None,
    }
    user.update(overrides)
    return {"data": user}


def _by_usernames_payload(users: list[dict]):
    return {"data": list(users)}


def _by_ids_payload(users: list[dict]):
    return {"data": list(users)}


def _details_payload(
    *,
    tweet_id: str = "t-art",
    text: str = "Full article text body",
    title: str | None = "Details title",
    preview: str | None = "Details preview",
    cover: str | None = "https://details.test/cover.jpg",
    include_article: bool = True,
):
    tweet: dict = {"id": tweet_id}
    if include_article:
        tweet["article"] = {
            "title": title,
            "text": text,
            "previewText": preview,
            "coverImageUrl": cover,
        }
    return {"data": {"tweet": tweet}}


def _usage_payload(
    available_units: int = 108766,
    plan_remaining: int = 98766,
    payg_available: int = 10000,
):
    return {
        "data": {
            "availableUnits": available_units,
            "plan": {"remainingUnits": plan_remaining},
            "payg": {"availableUnits": payg_available},
            "rateLimit": {"limit": 2, "remaining": 2},
        }
    }


def _client_with_transport(handler, **client_kwargs) -> TwitterClient:
    client = TwitterClient(**client_kwargs)
    client._client = httpx.AsyncClient(
        base_url=BASE_URL,
        transport=httpx.MockTransport(handler),
    )
    return client


def _path(request: httpx.Request) -> str:
    return request.url.path


# ── TC-001 ～ TC-004：配置 / 验证入口 ────────────────────────────────


def test_config_defaults_and_init_template_point_to_tweetapi():
    """TC-DSH-005-001：默认配置、初始化模板、.env.example 指向 TweetAPI。"""
    from src.cli.init_command import _build_env_content
    from src.config import Settings

    fields = Settings.model_fields
    assert fields["twitter_base_url"].default == "https://api.tweetapi.com/tw-v2"
    # Q-04 未裁：数值保持旧 credits 时代默认，不得擅改
    assert fields["twitter_balance_warning_threshold"].default == 50000
    assert fields["twitter_balance_danger_threshold"].default == 10000

    env_content = _build_env_content("k", "j")
    assert "TWITTER_BASE_URL=https://api.tweetapi.com/tw-v2" in env_content
    assert "twitterapi.io" not in env_content

    root = Path(__file__).resolve().parents[2]
    env_example = (root / ".env.example").read_text(encoding="utf-8")
    assert "TWITTER_BASE_URL=https://api.tweetapi.com/tw-v2" in env_example
    assert "twitterapi.io" not in env_example


@pytest.mark.asyncio
async def test_legacy_base_url_validation_refuses_old_supplier(monkeypatch):
    """TC-DSH-005-002：部署仍写旧地址时验证不健康、点名旧供应商、不发请求。"""
    from src.shared.connectivity_check import check_twitter_api

    monkeypatch.setenv("TWITTER_BASE_URL", "https://api.twitterapi.io/twitter")
    monkeypatch.setenv("TWITTER_API_KEY", "x")

    requests: list = []

    class _FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, *args, **kwargs):
            requests.append((args, kwargs))
            raise AssertionError("旧域名不应被请求")

    monkeypatch.setattr(
        "src.shared.connectivity_check.httpx.AsyncClient", _FakeAsyncClient
    )
    result = await check_twitter_api()

    assert result["status"] == "unhealthy"
    assert "twitterapi.io" in result["error"]
    assert "旧" in result["error"]
    assert requests == []


@pytest.mark.asyncio
async def test_validation_uses_free_account_usage_endpoint(monkeypatch):
    """TC-DSH-005-003：验证走免费 /account/usage，healthy 带 latency_ms。"""
    from src.shared.connectivity_check import check_twitter_api

    monkeypatch.setenv("TWITTER_BASE_URL", BASE_URL)
    monkeypatch.setenv("TWITTER_API_KEY", "test-key")

    captured: dict = {}

    class _FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, **kwargs):
            captured["url"] = url
            captured["kwargs"] = kwargs
            return SimpleNamespace(status_code=200)

    monkeypatch.setattr(
        "src.shared.connectivity_check.httpx.AsyncClient", _FakeAsyncClient
    )
    result = await check_twitter_api()

    assert result["status"] == "healthy"
    assert isinstance(result["latency_ms"], int)
    assert captured["url"].rstrip("/").endswith("/tw-v2/account/usage")
    assert "userName" not in (captured["kwargs"].get("params") or {})
    # 免费账户用量 fixture 的可用字段存在（供后续 Q-03 终态测试使用）
    assert _usage_payload()["data"]["availableUnits"] == 108766


@pytest.mark.asyncio
async def test_validation_401_reports_credential_problem(monkeypatch):
    """TC-DSH-005-004：401 不重试且明确凭证问题。"""
    from src.shared.connectivity_check import check_twitter_api

    monkeypatch.setenv("TWITTER_BASE_URL", BASE_URL)
    monkeypatch.setenv("TWITTER_API_KEY", "bad-key")

    calls: list = []

    class _FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, **kwargs):
            calls.append(url)
            return SimpleNamespace(status_code=401)

    monkeypatch.setattr(
        "src.shared.connectivity_check.httpx.AsyncClient", _FakeAsyncClient
    )
    result = await check_twitter_api()

    assert result["status"] == "unhealthy"
    assert "凭证" in result["error"]
    assert "401" in result["error"]
    assert len(calls) == 1


# ── TC-005 ～ TC-007：时间线（数字 ID、字段、翻页） ──────────────────


@pytest.mark.asyncio
async def test_timeline_resolves_numeric_id_once():
    """TC-DSH-005-005：by-username 解析一次，之后按数字 userId 取时间线。"""
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if _path(request).endswith("/user/by-username"):
            assert request.url.params["username"] == "alpha"
            return httpx.Response(200, json=_by_username_payload("1001", "alpha"))
        assert _path(request).endswith("/user/tweets-and-replies")
        cursor = request.url.params.get("cursor")
        if cursor == "c1":
            return httpx.Response(
                200,
                json=_timeline_page([_tweetapi_tweet("2002")], None),
            )
        return httpx.Response(
            200,
            json=_timeline_page([_tweetapi_tweet("2001")], "c1"),
        )

    client = _client_with_transport(handler)
    try:
        first = await client.fetch_user_tweets("alpha")
        second = await client.fetch_user_tweets("alpha", cursor="c1")
    finally:
        await client.close()

    assert isinstance(first, Success)
    assert isinstance(second, Success)
    by_username = [r for r in requests if _path(r).endswith("/user/by-username")]
    timeline = [r for r in requests if _path(r).endswith("/user/tweets-and-replies")]
    assert len(by_username) == 1
    assert len(timeline) == 2
    assert timeline[0].url.params["userId"] == "1001"
    assert timeline[1].url.params["userId"] == "1001"
    assert timeline[1].url.params["cursor"] == "c1"


@pytest.mark.asyncio
async def test_timeline_response_fields_are_preserved():
    """TC-DSH-005-006：TweetAPI 时间线字段完整映射到内部形状并 parse。"""
    from src.scraper.domain.models import ReferenceType
    from src.scraper.parser import TweetParser

    retweet = _tweetapi_tweet(
        "9001",
        text="RT wrapper full text",
        author=_author("3001", "retweeter", "Retweeter"),
        fullText="TRUNCATED",
        retweetedTweet={
            "id": "8001",
            "text": "original retweeted text",
            "author": {"id": "8101", "username": "orig", "name": "Orig"},
            "media": [_media("rt-media", url="https://example.test/rt.jpg")],
        },
        media=[_media("main-media")],
    )
    quoted = _tweetapi_tweet(
        "9002",
        text="Quote wrapper text",
        author=_author("3002", "quoter", "Quoter"),
        quotedTweet={
            "id": "8002",
            "text": "quoted source text",
            "author": {"id": "8202", "username": "quoted_src", "name": "QS"},
            "media": [_media("quote-media")],
        },
    )
    reply = _tweetapi_tweet(
        "9003",
        text="Reply wrapper text",
        author=_author("3003", "replier", "Replier"),
        replyTo={"tweetId": "8003"},
    )
    plain = _tweetapi_tweet(
        "9004",
        text="Full plain text body which is longer than the truncated field",
        author=_author("3004", "plain_author", "Plain"),
        fullText="TRUNCATED",
        article={
            "title": "Preview title",
            "previewText": "Preview text",
            "coverImageUrl": "https://example.test/cover.jpg",
        },
    )
    page = _timeline_page([retweet, quoted, reply, plain], "next-1")

    def handler(request: httpx.Request) -> httpx.Response:
        if _path(request).endswith("/user/by-username"):
            return httpx.Response(200, json=_by_username_payload("1001", "alpha"))
        return httpx.Response(200, json=page)

    client = _client_with_transport(handler)
    try:
        result = await client.fetch_user_tweets("alpha")
    finally:
        await client.close()

    assert isinstance(result, Success)
    raw = result.unwrap()
    assert raw["next_cursor"] == "next-1"
    parsed = {tweet.tweet_id: tweet for tweet in TweetParser().parse_tweet_response(raw)}
    assert set(parsed) == {"9001", "9002", "9003", "9004"}

    rt = parsed["9001"]
    assert rt.text == "RT wrapper full text"
    assert rt.text != "TRUNCATED"
    assert rt.created_at.tzinfo is not None
    assert rt.author_username == "retweeter"
    assert rt.author_user_id == "3001"
    assert rt.reference_type == ReferenceType.retweeted
    assert rt.referenced_tweet_id == "8001"
    assert rt.referenced_tweet_text == "original retweeted text"
    assert rt.referenced_tweet_author_username == "orig"
    assert rt.referenced_tweet_media is not None
    assert rt.referenced_tweet_media[0].media_key == "rt-media"
    assert rt.media is not None
    assert rt.media[0].media_key == "main-media"
    assert rt.media[0].preview_image_url == "https://example.test/thumb.jpg"
    assert rt.media[0].width == 1200
    assert rt.media[0].alt_text == "alt text"

    assert parsed["9002"].reference_type == ReferenceType.quoted
    assert parsed["9002"].referenced_tweet_id == "8002"
    assert parsed["9003"].reference_type == ReferenceType.replied_to
    assert parsed["9003"].referenced_tweet_id == "8003"

    article_tweet = parsed["9004"]
    assert article_tweet.text == (
        "Full plain text body which is longer than the truncated field"
    )
    assert article_tweet.article_preview is not None
    assert article_tweet.article_preview.title == "Preview title"
    assert article_tweet.article_preview.preview_text == "Preview text"
    assert article_tweet.article_preview.cover_media_img_url == (
        "https://example.test/cover.jpg"
    )


@pytest.mark.asyncio
async def test_timeline_pagination_uses_next_cursor():
    """TC-DSH-005-007：pagination.nextCursor → next_cursor，无游标即停。"""
    timeline_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if _path(request).endswith("/user/by-username"):
            return httpx.Response(200, json=_by_username_payload("1001", "alpha"))
        timeline_requests.append(request)
        cursor = request.url.params.get("cursor")
        if cursor is None:
            return httpx.Response(
                200, json=_timeline_page([_tweetapi_tweet("3001")], "c1")
            )
        if cursor == "c1":
            return httpx.Response(
                200, json=_timeline_page([_tweetapi_tweet("3002")], "c2")
            )
        return httpx.Response(
            200, json=_timeline_page([_tweetapi_tweet("3003")], None)
        )

    client = _client_with_transport(handler)
    pages: list[dict] = []
    try:
        async for page in client.fetch_user_tweets_paginated(
            "alpha", max_pages=5, page_delay=0
        ):
            pages.append(page)
    finally:
        await client.close()

    assert len(pages) == 3
    assert pages[0]["next_cursor"] == "c1"
    assert pages[1]["next_cursor"] == "c2"
    assert "next_cursor" not in pages[2]
    assert len(timeline_requests) == 3
    assert timeline_requests[0].url.params.get("cursor") is None
    assert timeline_requests[1].url.params["cursor"] == "c1"
    assert timeline_requests[2].url.params["cursor"] == "c2"


# ── TC-008 ～ TC-009：搜索与空页 ────────────────────────────────────


@pytest.mark.asyncio
async def test_search_uses_type_latest_and_next_cursor():
    """TC-DSH-005-008：/search?type=Latest，query 原样，游标来自 pagination。"""
    captured: dict = {}
    query = "(from:a OR from:b) include:nativeretweets since_id:5"

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["params"] = dict(request.url.params)
        return httpx.Response(
            200,
            json=_search_page([_tweetapi_tweet("5001")], "next-1"),
        )

    client = _client_with_transport(handler)
    try:
        result = await client.search_tweets_incremental(query, cursor=None)
    finally:
        await client.close()

    assert isinstance(result, Success)
    assert captured["path"].endswith("/tw-v2/search")
    assert captured["params"]["query"] == query
    assert captured["params"]["type"] == "Latest"
    assert "queryType" not in captured["params"]
    assert result.unwrap()["next_cursor"] == "next-1"
    assert result.unwrap()["data"][0]["id"] == "5001"


@pytest.mark.asyncio
async def test_empty_search_page_stops_without_next_request():
    """TC-DSH-005-009：搜索首页空数组只请求 1 次、不推水位、不报错。"""
    from src.scraper.domain.models import SaveResult
    from src.scraper.domain.scrape_group_state import ScrapeGroupState
    from src.scraper.services.incremental_scrape_service import IncrementalScrapeService

    class _EmptyParser:
        def parse_tweet_response(self, raw_data):
            return []

    class _EmptyValidator:
        def validate_and_clean_batch(self, tweets):
            return []

    class _TweetRepo:
        def __init__(self):
            self.saved = []

        async def save_tweets(self, tweets, early_stop_threshold=5):
            self.saved.extend(tweets)
            return SaveResult(
                success_count=0, skipped_count=0, error_count=0, saved_tweet_ids=[]
            )

    class _FakeClient:
        def __init__(self):
            self.incremental_calls = []

        async def search_tweets_incremental(self, query, *, cursor=None):
            self.incremental_calls.append({"query": query, "cursor": cursor})
            return Success({"data": [], "next_cursor": "still-there"})

    class _StateRepo:
        async def upsert_group(self, state):
            return None

    repo = _TweetRepo()
    fake_client = _FakeClient()
    service = IncrementalScrapeService(
        client=fake_client,
        parser=_EmptyParser(),
        validator=_EmptyValidator(),
        state_repo=_StateRepo(),
        tweet_repo=repo,
    )
    state = ScrapeGroupState(
        group_id="g1",
        usernames=["alice"],
        since_id="100",
        bridge_done=True,
    )

    outcome = await service._run_group(state)

    assert len(fake_client.incremental_calls) == 1
    assert state.since_id == "100"
    assert outcome.complete is True
    assert repo.saved == []


# ── TC-010 ～ TC-011：Article ───────────────────────────────────────


@pytest.mark.asyncio
async def test_article_details_maps_plain_text_and_no_html(monkeypatch):
    """TC-DSH-005-010：data.tweet.article.text → 落盘纯文本，content_html=None。"""
    from src.scraper.domain.models import ArticlePreview, Tweet
    from src.scraper.services.article_fetch_service import ArticleFetchService

    requests: list[httpx.Request] = []
    article_text = "Full article text body from TweetAPI details"

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert _path(request).endswith("/tweet/details")
        assert request.url.params["tweetId"] == "t-art"
        return httpx.Response(
            200, json=_details_payload(tweet_id="t-art", text=article_text)
        )

    client = _client_with_transport(handler)
    saved: list = []

    class _Repo:
        async def article_exists(self, tweet_id: str) -> bool:
            return False

        async def save_article(self, article) -> bool:
            saved.append(article)
            return True

    monkeypatch.setattr("src.data_layer.provider.get_article_repo", lambda: _Repo())
    monkeypatch.setattr(
        "src.scraper.services.article_fetch_service.asyncio.sleep", AsyncMock()
    )
    tweet = Tweet(
        tweet_id="t-art",
        text="tweet text",
        created_at=datetime.now(UTC),
        author_username="alpha",
        article_preview=ArticlePreview(
            title="Preview title",
            preview_text="Preview text",
            cover_media_img_url="https://preview.test/cover.jpg",
        ),
    )
    try:
        await ArticleFetchService(client).fetch_and_save_articles([tweet])
    finally:
        await client.close()

    assert len(requests) == 1
    assert len(saved) == 1
    article = saved[0]
    assert article.content == article_text
    assert article.title == "Details title"
    assert article.preview_text == "Details preview"
    assert article.cover_image_url == "https://details.test/cover.jpg"
    assert article.content_html is None


@pytest.mark.asyncio
async def test_plain_tweet_has_no_article_request(monkeypatch):
    """TC-DSH-005-011：无 article 预览不取文、不产生文章记录。"""
    from src.scraper.domain.models import Tweet
    from src.scraper.services.article_fetch_service import ArticleFetchService

    client = Mock()
    client.fetch_article = AsyncMock()
    repo_calls: list = []

    class _Repo:
        async def article_exists(self, tweet_id: str) -> bool:
            repo_calls.append(("exists", tweet_id))
            return False

        async def save_article(self, article) -> bool:
            repo_calls.append(("save", article))
            return True

    monkeypatch.setattr("src.data_layer.provider.get_article_repo", lambda: _Repo())
    tweet = Tweet(
        tweet_id="plain-1",
        text="Just a plain tweet",
        created_at=datetime.now(UTC),
        author_username="alpha",
        article_preview=None,
    )

    await ArticleFetchService(client).fetch_and_save_articles([tweet])

    assert client.fetch_article.await_count == 0
    assert repo_calls == []


# ── TC-012 ～ TC-014：档案同步与改名检测 ────────────────────────────


def _full_profile_record(user_id: str = "1001", username: str = "alice") -> dict:
    return {
        "id": user_id,
        "userName": username,
        "name": "Alice",
        "profilePicture": "https://example.test/avatar.png",
        "coverPicture": "https://example.test/banner.png",
        "description": "Analyst bio",
        "location": "Earth",
        "followers": 123,
        "following": 45,
        "statusesCount": 67,
        "favouritesCount": 89,
        "mediaCount": 12,
        "createdAt": "2020-01-02T03:04:05.000Z",
        "isBlueVerified": True,
        "verifiedType": "blue",
        "isAutomated": False,
        "possiblySensitive": False,
        "pinnedTweetIds": None,
        "unavailable": False,
        "unavailableReason": None,
    }


@pytest.mark.asyncio
async def test_profile_sync_uses_full_profiles_not_by_ids(monkeypatch):
    """TC-DSH-005-012：自动档案同步走 by-usernames，不用 by-ids 稀疏结果。"""
    from src.scraper.services.profile_sync_service import ProfileSyncService

    requests: list[httpx.Request] = []
    raw_user = {
        "id": "1001",
        "username": "alice",
        "name": "Alice",
        "avatar": "https://example.test/avatar.png",
        "banner": "https://example.test/banner.png",
        "bio": "Analyst bio",
        "location": "Earth",
        "followerCount": 123,
        "followingCount": 45,
        "tweetCount": 67,
        "favoritesCount": 89,
        "mediaCount": 12,
        "createdAt": "2020-01-02T03:04:05.000Z",
        "isBlueVerified": True,
        "verifiedType": "blue",
        "isAutomated": False,
        "possiblySensitive": False,
        "pinnedTweetIds": None,
        "isUnavailable": False,
        "unavailableReason": None,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert _path(request).endswith("/user/by-usernames")
        assert request.url.params["usernames"] == "alice"
        return httpx.Response(200, json=_by_usernames_payload([raw_user]))

    class _ProfileRepo:
        def __init__(self):
            self.profiles: list = []
            self.raw_data_map: dict | None = None

        async def upsert_profiles(self, profiles, raw_data_map=None):
            self.profiles = list(profiles)
            self.raw_data_map = raw_data_map
            return len(profiles)

    repo = _ProfileRepo()
    monkeypatch.setattr(
        "src.data_layer.provider.get_profile_repo", lambda: repo
    )
    client = _client_with_transport(handler, max_retries=0)
    try:
        await ProfileSyncService(client).sync_user_profiles(["alice"])
    finally:
        await client.close()

    assert len(requests) == 1
    assert all("by-ids" not in _path(request) for request in requests)
    assert len(repo.profiles) == 1
    profile = repo.profiles[0]
    assert profile.followers_count == 123
    assert profile.description == "Analyst bio"
    assert profile.account_created_at == "2020-01-02T03:04:05.000Z"
    assert profile.platform_user_id == "1001"


@pytest.mark.asyncio
async def test_rename_detection_by_ids_still_works(monkeypatch):
    """TC-DSH-005-013：404 改名仍按 platform_user_id 的 by-ids 取新 username。"""
    from src.scraper.services.profile_sync_service import ProfileSyncService

    class _FollowRepo:
        def __init__(self):
            self.updated: list = []

        async def get_follow_by_username(self, username: str):
            return SimpleNamespace(platform_user_id="1001")

        async def update_username(self, old_username: str, new_username: str):
            self.updated.append((old_username, new_username))

    repo = _FollowRepo()
    monkeypatch.setattr("src.data_layer.provider.get_follows_repo", lambda: repo)

    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json=_by_ids_payload(
                [
                    {
                        "id": "1001",
                        "username": "new_name",
                        "name": "New Name",
                        "avatar": "https://example.test/avatar.png",
                    }
                ]
            ),
        )

    client = _client_with_transport(handler, max_retries=0)
    try:
        assert await ProfileSyncService(client).detect_and_fix_rename("old_name") == (
            "new_name"
        )
    finally:
        await client.close()
    assert repo.updated == [("old_name", "new_name")]
    assert requests[0].url.path.endswith("/user/by-ids")
    assert requests[0].url.params["userIds"] == "1001"

    def empty_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_by_ids_payload([]))

    empty_client = _client_with_transport(empty_handler, max_retries=0)
    try:
        assert (
            await ProfileSyncService(empty_client).detect_and_fix_rename("old_name")
            is None
        )
    finally:
        await empty_client.close()
    assert repo.updated == [("old_name", "new_name")]


@pytest.mark.asyncio
async def test_manual_profile_sync_uses_full_profiles(monkeypatch):
    """TC-DSH-005-014：手动 /follows/sync-profiles 也走 by-usernames 完整档案。"""
    from src.preference.api.scraper_config_router import sync_user_profiles

    full = _full_profile_record("1001", "alice")

    class _CMClient:
        def __init__(self):
            self.fetch_user_profiles_by_usernames = AsyncMock(
                return_value=Success([full])
            )
            self.exited = False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            self.exited = True
            return False

    client = _CMClient()
    follows_repo = Mock()
    follows_repo.get_all_follows = AsyncMock(return_value=[Mock(username="alice")])
    profile_repo = Mock()
    profile_repo.upsert_profiles = AsyncMock(return_value=1)

    monkeypatch.setattr(
        "src.preference.api.scraper_config_router.get_follows_repo",
        lambda: follows_repo,
    )
    monkeypatch.setattr(
        "src.scraper.client.TwitterClient", lambda: client
    )
    monkeypatch.setattr(
        "src.data_layer.provider.get_profile_repo", lambda: profile_repo
    )

    result = await sync_user_profiles(admin=Mock())

    client.fetch_user_profiles_by_usernames.assert_awaited_once_with(["alice"])
    assert result.synced == 1
    assert "成功同步" in result.message
    assert client.exited is True
    profile_repo.upsert_profiles.assert_awaited_once()


# ── TC-015：来源候选试读 ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_candidate_sample_keeps_numeric_id_and_sample_limit(
    monkeypatch, tmp_path
):
    """TC-DSH-005-015：候选样本最多 20 条倒序、带 fetched_at；失败抛外部错误。"""
    from src.preference.infrastructure.file_follow_repository import FileFollowStore
    from src.preference.services.scraper_config_service import ScraperConfigService
    from src.source_candidates.infrastructure.file_source_candidate_repository import (
        FileSourceCandidateStore,
    )
    from src.source_candidates.models import MiningSignal, SourceCandidate
    from src.source_candidates.services.candidate_service import (
        CandidateExternalError,
        CandidateService,
    )

    monkeypatch.setenv("XWATCHER_DATA_ROOT", str(tmp_path))

    def _candidate(candidate_id: str):
        now = datetime.now(UTC)
        return SourceCandidate(
            candidate_id=candidate_id,
            username=candidate_id,
            mining=MiningSignal(first_discovered_at=now, last_mined_at=now),
        )

    def _tweets_for(username: str, count: int = 24):
        base = datetime(2025, 10, 1, tzinfo=UTC)
        tweets = []
        # 特意乱序：分钟偏移按下标倒序分配（created_at 与 id 反序）
        for index in range(count):
            minutes = (count - index) * 7
            tweets.append(
                {
                    "id": str(index + 1),
                    "text": f"sample tweet {index}",
                    "created_at": (base + timedelta(minutes=minutes)).isoformat(),
                    "author_id": "123456" if username == "candidatea" else "654321",
                }
            )
        user_id = "123456" if username == "candidatea" else "654321"
        return {
            "data": tweets,
            "includes": {
                "users": [
                    {
                        "id": user_id,
                        "username": username,
                        "name": "Candidate",
                        "numeric_id": user_id,
                    }
                ]
            },
        }

    class _FakeClient:
        def __init__(self):
            self.fail_for: set[str] = set()

        async def fetch_user_info_by_username(self, username):
            user_id = "123456" if username == "candidatea" else "654321"
            return Success(
                {
                    "id": user_id,
                    "userName": username,
                    "name": "Candidate",
                    "description": "bio",
                    "followers": 10,
                    "statusesCount": 3,
                    "createdAt": "2020-01-01T00:00:00.000Z",
                    "unavailable": False,
                }
            )

        async def fetch_user_tweets(self, username):
            if username in self.fail_for:
                return Failure(TwitterClientError("upstream failed"))
            payload = _tweets_for(username)
            return Success(payload)

    store = FileSourceCandidateStore(tmp_path)
    follow_store = FileFollowStore(tmp_path)
    await store.upsert_candidate(_candidate("candidatea"))
    await store.upsert_candidate(_candidate("candidateb"))

    client = _FakeClient()
    service = CandidateService(
        store,
        follow_store,
        ScraperConfigService(follow_store),
        client,
    )

    result = await service.fetch_sample("candidatea")

    stored = await store.get_candidate("candidatea")
    assert stored is not None
    assert stored.platform_user_id == "123456"
    assert result["sample_count"] == 20
    assert stored.sample is not None
    assert len(stored.sample.tweets) == 20
    assert stored.sample.fetched_at is not None
    # 期望顺序自己从 fixture 的 created_at 推导（不调用产品排序函数）
    created = [tweet["created_at"] for tweet in stored.sample.tweets]
    assert created == sorted(created, reverse=True)

    client.fail_for.add("candidateb")
    with pytest.raises(CandidateExternalError):
        await service.fetch_sample("candidateb")
    failed = await store.get_candidate("candidateb")
    assert failed is not None
    assert failed.sample is None


# ── TC-018 ～ TC-021：错误分类与重试 ────────────────────────────────


@pytest.mark.asyncio
async def test_balance_service_uses_new_usage_payload():
    """TC-DSH-005-016：Q-03 已裁，余额服务读 data.availableUnits（108766）。"""
    from src.scraper.account_info_service import AccountInfoService

    class _FakeClient:
        async def fetch_account_info(self):
            return Success(
                {
                    "availableUnits": 108766,
                    "plan": {"remainingUnits": 98766},
                    "payg": {"availableUnits": 10000},
                    # 旧字段即使残留也不得再被读取
                    "recharge_credits": 1,
                }
            )

    service = AccountInfoService(_FakeClient())
    result = await service.get_balance()

    assert result["recharge_credits"] == 108766
    assert result["source"] == "live"
    assert result["fetched_at"] is not None
    assert result["fetched_at"].tzinfo is not None
    assert result["error"] is None


@pytest.mark.asyncio
async def test_balance_source_states_preserved():
    """TC-DSH-005-017：live→cache→stale→error 四态与缓存 600s 语义保留。"""
    from src.scraper.account_info_service import AccountInfoService

    assert AccountInfoService.CACHE_TTL_SECONDS == 600

    class _Client:
        def __init__(self):
            self.calls = 0
            self.result = Success(
                {
                    "availableUnits": 108766,
                    "plan": {"remainingUnits": 98766},
                    "payg": {"availableUnits": 10000},
                }
            )

        async def fetch_account_info(self):
            self.calls += 1
            return self.result

    client = _Client()
    service = AccountInfoService(client)

    live = await service.get_balance()
    assert live["source"] == "live"
    assert live["recharge_credits"] == 108766

    cached = await service.get_balance()
    assert cached["source"] == "cache"
    assert cached["recharge_credits"] == 108766
    assert client.calls == 1  # cache 不重复调用 client

    client.result = Failure(TwitterClientError("boom"))
    stale = await service.get_balance(force_refresh=True)
    assert stale["source"] == "stale"
    assert stale["recharge_credits"] == 108766
    assert stale["error"] == "boom"
    assert stale["fetched_at"] is not None

    fresh_service = AccountInfoService(client)
    fresh = await fresh_service.get_balance()
    assert fresh["source"] == "error"
    assert fresh["recharge_credits"] is None
    assert fresh["fetched_at"] is None
    assert fresh["error"] == "boom"


@pytest.mark.asyncio
async def test_twitter_balance_route_returns_selected_units_and_thresholds(monkeypatch):
    """TC-DSH-005-026：余额路由把 service 结果与 settings 阈值映射为响应。"""
    from src.api.routes.status import get_twitter_balance

    fetched_at = datetime(2026, 12, 22, 2, 0, tzinfo=UTC)
    fake_service = Mock()
    fake_service.get_balance = AsyncMock(
        return_value={
            "recharge_credits": 108766,
            "fetched_at": fetched_at,
            "source": "stale",
            "error": "boom",
        }
    )
    monkeypatch.setattr(
        "src.scraper.account_info_service.get_account_info_service",
        lambda: fake_service,
    )
    monkeypatch.setattr(
        "src.api.routes.status.get_settings",
        lambda: SimpleNamespace(
            twitter_balance_warning_threshold=77777,
            twitter_balance_danger_threshold=33333,
        ),
    )

    response = await get_twitter_balance(force=True, current_user=Mock())

    fake_service.get_balance.assert_awaited_once_with(force_refresh=True)
    assert response.recharge_credits == 108766
    assert response.fetched_at == fetched_at
    assert response.source == "stale"
    assert response.error == "boom"
    assert response.warning_threshold == 77777
    assert response.danger_threshold == 33333


# ── TC-018 ～ TC-021：错误分类与重试（续） ──────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code",
    ["QUOTA_EXHAUSTED", "SUBSCRIPTION_INACTIVE", "API_KEY_QUOTA_EXHAUSTED"],
)
async def test_quota_exhausted_429_not_retried(code):
    """TC-DSH-005-018：429 额度耗尽 / 订阅失效不重试，文案可操作。"""
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            429,
            json={"statusCode": 429, "message": "quota", "code": code},
            headers={"Retry-After": "2"},
        )

    client = _client_with_transport(handler, max_retries=5)
    try:
        result = await client.fetch_article("t1")
    finally:
        await client.close()

    assert isinstance(result, Failure)
    error = result.failure()
    assert len(requests) == 1
    assert error.category in {"quota_exhausted", "subscription_inactive"}
    assert ("充值" in error.message) or ("套餐" in error.message)
    assert error.retry_after is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "code", "retry_after"),
    [
        (429, "RATE_LIMITED", "2"),
        (503, "SEARCH_BUSY", "1"),
    ],
)
async def test_transient_429_and_503_obey_retry_after(
    monkeypatch, caplog, status_code, code, retry_after
):
    """TC-DSH-005-019：429 限流 / 503 搜索繁忙按 Retry-After 等待后有界重试。"""
    requests: list[httpx.Request] = []
    sleep = AsyncMock()
    monkeypatch.setattr("src.scraper.client.asyncio.sleep", sleep)

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(
                status_code,
                json={"statusCode": status_code, "message": code, "code": code},
                headers={"Retry-After": retry_after},
            )
        return httpx.Response(200, json=_details_payload(include_article=False))

    caplog.set_level(logging.WARNING, logger="src.scraper.client")
    client = _client_with_transport(handler, max_retries=5)
    try:
        result = await client.fetch_article("t1")
    finally:
        await client.close()

    assert isinstance(result, Success)
    assert len(requests) == 2
    assert sleep.await_count == 1
    assert sleep.await_args.args[0] == float(retry_after)
    assert code in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [401, 403])
async def test_auth_401_403_not_retried(status_code):
    """TC-DSH-005-020：401/403 不重试，明确凭证问题。"""
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status_code, json={"message": "bad key"})

    client = _client_with_transport(handler, max_retries=5)
    try:
        result = await client.fetch_article("t1")
    finally:
        await client.close()

    assert isinstance(result, Failure)
    error = result.failure()
    assert len(requests) == 1
    assert error.category == "auth"
    assert "凭证" in error.message
    assert str(status_code) in error.message


@pytest.mark.asyncio
async def test_retry_cap_is_five_retries(monkeypatch):
    """TC-DSH-005-021：默认最多 5 次重试（不含首次）→ 6 次请求、5 次 sleep。"""
    requests: list[httpx.Request] = []
    sleep = AsyncMock()
    monkeypatch.setattr("src.scraper.client.asyncio.sleep", sleep)

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(500, json={"message": "boom"})

    client = _client_with_transport(handler)  # 默认 max_retries=5
    try:
        result = await client.fetch_article("t1")
    finally:
        await client.close()

    assert isinstance(result, Failure)
    assert len(requests) == 6
    assert sleep.await_count == 5
    assert result.failure().category == "server_error"


# ── TC-022：真实临时数据根写入 / 去重 ───────────────────────────────


@pytest.mark.asyncio
async def test_existing_data_read_and_duplicate_insert_unchanged(monkeypatch, tmp_path):
    """TC-DSH-005-022：临时数据根写入同一 Tweet 二次只跳过，读得回、条数不变。"""
    from src.scraper.infrastructure.file_tweet_repository import FileTweetStore
    from src.scraper.parser import TweetParser

    monkeypatch.setenv("XWATCHER_DATA_ROOT", str(tmp_path))

    page = _timeline_page(
        [
            _tweetapi_tweet(
                "77001",
                text="dedup fixture tweet",
                created_at="2025-10-02T05:47:48.000Z",
                author=_author("2001", "alpha", "Alpha"),
            )
        ]
    )
    def handler(request: httpx.Request) -> httpx.Response:
        if _path(request).endswith("/user/by-username"):
            return httpx.Response(200, json=_by_username_payload("1001", "alpha"))
        return httpx.Response(200, json=page)

    client = _client_with_transport(handler)
    try:
        result = await client.fetch_user_tweets("alpha")
    finally:
        await client.close()
    assert isinstance(result, Success)
    tweets = TweetParser().parse_tweet_response(result.unwrap())
    assert len(tweets) == 1
    tweet = tweets[0]

    repo = FileTweetStore(tmp_path)
    first = await repo.save_tweets([tweet], early_stop_threshold=0)
    second = await repo.save_tweets([tweet], early_stop_threshold=0)

    assert first.success_count == 1
    assert second.skipped_count == 1
    stored = await repo.get_all_tweets()
    assert len(stored) == 1
    assert stored[0].tweet_id == "77001"
    assert stored[0].text == "dedup fixture tweet"


# ── TC-025：既有测试文件 66 个 test 函数锚点 ─────────────────────────


def test_five_affected_test_files_keep_66_test_functions():
    """TC-DSH-005-025：5 个既有测试文件 43+4+4+4+11 = 66，test_config_routes 不在此集合。"""
    root = Path(__file__).resolve().parents[2]
    expected = {
        "tests/scraper/test_twitter_client.py": 43,
        "tests/scraper/test_chg033_client_characterization.py": 4,
        "tests/scraper/test_chg033_client_refactor.py": 4,
        "tests/mcp/test_source_candidate_tools.py": 4,
        "tests/preference/test_scraper_config_router.py": 11,
    }
    total = 0
    for relative, count in expected.items():
        path = root / relative
        assert path.is_file(), relative
        tree = ast.parse(path.read_text(encoding="utf-8"))
        actual = sum(
            1
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name.startswith("test_")
        )
        assert actual == count, (relative, actual, count)
        total += actual
    assert total == 66

    config_routes = root / "tests/api/test_config_routes.py"
    tree = ast.parse(config_routes.read_text(encoding="utf-8"))
    assert (
        sum(
            1
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name.startswith("test_")
        )
        == 6
    )
