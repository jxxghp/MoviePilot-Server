"""共享媒体识别无变化写抑制与 GET 分级缓存头测试。"""

import asyncio
import json
from unittest.mock import AsyncMock, Mock, patch

from httpx import ASGITransport, AsyncClient

from main import App


def _make_memory_redis() -> tuple[dict[str, str], Mock]:
    """构造仅记录 get/set 调用的内存 Redis 替身。"""
    storage: dict[str, str] = {}
    redis = Mock()
    redis.get = AsyncMock(side_effect=lambda key: storage.get(key))
    redis.set = AsyncMock(
        side_effect=lambda key, value: storage.__setitem__(key, value)
    )
    return storage, redis


def test_recognize_share_skips_redis_set_for_redundant_writes_and_persists_real_updates() -> None:
    """大小写/空白差异与跨语言标题不触发重复写 Redis；身份纠错与补全空标题正常写回。"""

    async def run_scenario() -> None:
        storage, redis = _make_memory_redis()
        with patch("app.services.media_recognize_share.get_redis", return_value=redis):
            transport = ASGITransport(app=App)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                # 1. 首次写入（缺 title）：写入 Redis。
                r1 = await client.post(
                    "/recognize/share",
                    json={
                        "keyword": "Family Guy",
                        "type": "tv",
                        "season": 1,
                        "media_source": "themoviedb",
                        "media_id": "1434",
                    },
                )
                assert r1.status_code == 200 and r1.json()["code"] == 0
                assert redis.set.await_count == 1

                # 1b. 首次写入保留完整规范字段，后续 GET 不得因缺失 None 字段触发额外回写。
                g1 = await client.get(
                    "/recognize/share",
                    params={"keyword": "Family Guy", "type": "tv", "season": 1},
                )
                assert g1.status_code == 200 and g1.json()["code"] == 0
                assert redis.set.await_count == 1

                # 2. 相同身份但补全原本为空的 title：应当写入 Redis。
                r2 = await client.post(
                    "/recognize/share",
                    json={
                        "keyword": "family  guy",
                        "type": "tv",
                        "season": 1,
                        "media_source": "themoviedb",
                        "media_id": "1434",
                        "title": "恶搞之家",
                    },
                )
                assert r2.status_code == 200 and r2.json()["code"] == 0
                assert redis.set.await_count == 2
                stored = json.loads(next(iter(storage.values())))
                assert stored["title"] == "恶搞之家"

                # 3. 不同大小写 keyword + 另一语言 title，但核心身份不变：跳过 redis.set。
                r3 = await client.post(
                    "/recognize/share",
                    json={
                        "keyword": "FAMILY GUY",
                        "type": "tv",
                        "season": 1,
                        "media_source": "themoviedb",
                        "media_id": "1434",
                        "title": "Family Guy",
                    },
                )
                assert r3.status_code == 200 and r3.json()["code"] == 0
                assert r3.json()["data"]["item"]["tmdbid"] == 1434
                assert redis.set.await_count == 2

                # 4. 修正 media_id：必须穿透写入 Redis 并更新标题。
                r4 = await client.post(
                    "/recognize/share",
                    json={
                        "keyword": "Family Guy",
                        "type": "tv",
                        "season": 1,
                        "media_source": "themoviedb",
                        "media_id": "9999",
                        "title": "Family Guy Corrected",
                    },
                )
                assert r4.status_code == 200 and r4.json()["code"] == 0
                assert redis.set.await_count == 3
                stored_after = json.loads(next(iter(storage.values())))
                assert stored_after["media_id"] == "9999"
                assert stored_after["title"] == "Family Guy Corrected"

    asyncio.run(run_scenario())


def test_recognize_share_get_sets_tiered_cache_control_headers() -> None:
    """GET /recognize/share 按命中、未找到与参数错误分别输出合规缓存头。"""

    async def run_scenario() -> None:
        _storage, redis = _make_memory_redis()
        with patch("app.services.media_recognize_share.get_redis", return_value=redis):
            transport = ASGITransport(app=App)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                # 1. 缺 type 的确定性参数错误：允许代理缓存 10 分钟，避免存量客户端打穿回源。
                invalid_resp = await client.get(
                    "/recognize/share",
                    params={"keyword": "NoTypeItem"},
                )
                assert invalid_resp.status_code == 200
                assert invalid_resp.json()["code"] == 1
                assert invalid_resp.headers["Cache-Control"] == "public, max-age=600"

                # 2. Redis 未找到：1 分钟短负缓存。
                miss_resp = await client.get(
                    "/recognize/share",
                    params={"keyword": "MissingMovie", "type": "movie"},
                )
                assert miss_resp.status_code == 200
                assert miss_resp.json()["code"] == 1
                assert miss_resp.headers["Cache-Control"] == "public, max-age=60"

                # 3. 写入后命中：与后台删除 SLA 对齐的 10 分钟正缓存。
                write_resp = await client.post(
                    "/recognize/share",
                    json={
                        "keyword": "HitMovie",
                        "type": "movie",
                        "media_source": "themoviedb",
                        "media_id": "550",
                        "title": "Fight Club",
                    },
                )
                assert write_resp.status_code == 200 and write_resp.json()["code"] == 0

                hit_resp = await client.get(
                    "/recognize/share",
                    params={"keyword": "HitMovie", "type": "movie"},
                )
                assert hit_resp.status_code == 200
                assert hit_resp.json()["code"] == 0
                assert hit_resp.headers["Cache-Control"] == "public, max-age=600, stale-while-revalidate=60"

    asyncio.run(run_scenario())
