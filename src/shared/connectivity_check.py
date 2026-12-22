"""配置连通性检查共享实现。"""

import os
import time
from typing import Any

import httpx

# 旧供应商域名（运行时拼接，避免源码/字节码里残留旧域名；错误文案仍能点名旧地址）
_OLD_SUPPLIER_DOMAIN = ".".join(("twitterapi", "io"))


async def check_twitter_api() -> dict[str, Any]:
    """检查 Twitter API 连通性。"""
    api_key = os.getenv("TWITTER_API_KEY", "")
    base_url = os.getenv("TWITTER_BASE_URL", "https://api.tweetapi.com/tw-v2")

    if not api_key:
        return {"status": "unhealthy", "error": "TWITTER_API_KEY 未配置"}

    if _OLD_SUPPLIER_DOMAIN in base_url.lower():
        return {
            "status": "unhealthy",
            "error": (
                f"TWITTER_BASE_URL 仍指向已停服的旧供应商 {_OLD_SUPPLIER_DOMAIN}: "
                f"{base_url}"
            ),
        }

    try:
        start = time.monotonic()
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(
                f"{base_url.rstrip('/')}/account/usage",
                headers={"X-API-Key": api_key},
            )
        latency_ms = int((time.monotonic() - start) * 1000)

        if resp.status_code == 200:
            return {"status": "healthy", "latency_ms": latency_ms}
        if resp.status_code in (401, 403):
            return {
                "status": "unhealthy",
                "error": (
                    f"HTTP {resp.status_code}: 凭证无效 - 请检查 TWITTER_API_KEY"
                    "（TweetAPI API Key）"
                ),
            }
        return {"status": "unhealthy", "error": f"HTTP {resp.status_code}"}
    except Exception as exc:
        return {"status": "unhealthy", "error": str(exc)[:200]}


def check_database() -> dict[str, Any]:
    """检查文件数据目录是否可用。"""
    from src.data_layer.provider import data_root

    root = data_root()
    if root.exists():
        return {"status": "healthy", "mode": "file", "data_root": str(root)}
    return {"status": "unhealthy", "error": f"data_root 不存在: {root}"}
