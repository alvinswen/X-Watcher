"""User profile synchronization and rename repair services."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any, cast

from returns.result import Failure, Success

from src.scraper.client import TwitterClient

logger = logging.getLogger(__name__)


class ProfileSyncService:
    """Synchronize X profiles and repair username changes."""

    def __init__(self, client: TwitterClient | None = None) -> None:
        self._client = client or TwitterClient()

    async def detect_and_fix_rename(self, old_username: str) -> str | None:
        """检测用户改名并自动修复数据库记录。

        当抓取某个 username 返回 404 时调用此方法。
        如果数据库中有该用户的 platform_user_id，则通过
        TweetAPI ``/user/by-ids``（只读 username 的稀疏来源）查询最新 username。

        Returns:
            str | None: 新的 username，或 None（无法检测/修复）
        """
        try:
            from src.data_layer.provider import get_follows_repo

            repo = get_follows_repo()
            follow = await repo.get_follow_by_username(old_username)

            if not follow or not follow.platform_user_id:
                logger.warning(
                    "用户 %s 不存在或无 platform_user_id，无法检测改名",
                    old_username,
                )
                return None

            # 调用 by-ids 查询最新用户信息（改名检测只读 username）
            user_info_result = await self._client.fetch_user_info_by_ids(
                [follow.platform_user_id]
            )

            if isinstance(user_info_result, Failure):
                logger.error(
                    "查询用户信息失败: %s",
                    user_info_result.failure().message,
                )
                return None

            users = user_info_result.unwrap()
            if not users:
                logger.warning(
                    "platform_user_id %s 查询无结果（账号可能已被删除）",
                    follow.platform_user_id,
                )
                return None

            new_username = users[0].get("userName") or users[0].get("username")
            if not new_username:
                return None

            new_username = cast(str, new_username).lower()

            if new_username == old_username.lower():
                logger.info(
                    "用户名未变化，404 非改名导致: %s", old_username
                )
                return None

            # 更新 username
            await repo.update_username(old_username, new_username)

            logger.info(
                "用户改名已修复: %s -> %s (user_id=%s)",
                old_username, new_username, follow.platform_user_id,
            )
            return new_username

        except Exception as e:
            logger.error("改名检测失败: %s", e)
            return None

    async def sync_user_profiles(self, usernames: list[str]) -> None:
        """同步用户档案信息。

        按用户名批量调用 TweetAPI ``/user/by-usernames`` 获取完整档案并持久化；
        不使用稀疏的 by-ids 结果当完整档案。

        Args:
            usernames: 刚完成抓取的用户名列表
        """
        try:
            from src.data_layer.provider import get_profile_repo
            from src.preference.domain.models import XUserProfile

            cleaned = [u.strip() for u in usernames if u and u.strip()]
            if not cleaned:
                logger.debug("档案同步: 用户名为空，跳过")
                return

            # 完整档案来源：by-usernames（客户端按 <=100 分批）
            result = await self._client.fetch_user_profiles_by_usernames(cleaned)

            if not isinstance(result, Success):
                logger.warning(
                    "档案同步: API 调用失败: %s",
                    result.failure().message
                    if isinstance(result, Failure)
                    else f"非 Success 结果: {type(result)}",
                )
                return

            users_data = result.unwrap()
            if not users_data:
                logger.debug("档案同步: API 返回空结果")
                return

            # 转换为领域模型
            now = datetime.now(UTC).replace(tzinfo=None)
            profiles = []
            raw_data_map: dict[str, dict[str, Any]] = {}
            for u in users_data:
                profile = XUserProfile.from_api_response(u, fetched_at=now)
                if profile.platform_user_id:
                    profiles.append(profile)
                    raw_data_map[profile.platform_user_id] = u

            # 持久化
            profile_repo = get_profile_repo()
            count = await profile_repo.upsert_profiles(
                profiles, raw_data_map=raw_data_map
            )
            logger.info("档案同步完成: %d 个用户档案已更新", count)

        except Exception as e:
            logger.warning("档案同步失败（不影响抓取结果）: %s", e)

    async def close(self) -> None:
        """Close the underlying client for standalone use."""
        await self._client.close()
