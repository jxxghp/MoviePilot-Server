"""
共享媒体识别服务
"""
import json
import logging
import re
from datetime import datetime
from typing import Any, Optional

from app.core.config import settings
from app.core.media import (
    build_legacy_media_identity,
    resolve_legacy_media_identity,
    resolve_media_identity,
)
from app.db.redis import get_redis
from app.schemas.models import MediaRecognizeShareItem

logger = logging.getLogger(__name__)


class MediaRecognizeShareService:
    """共享媒体识别服务类"""

    _music_entity_types = frozenset({"recording", "album", "artist"})

    def __init__(self):
        self._started = False

    @property
    def _cache_namespace(self) -> str:
        """获取Redis缓存命名空间"""
        return settings.media_recognize_share_redis_prefix

    def _item_key(self, cache_key: str) -> str:
        """共享识别项存储键"""
        return f"{self._cache_namespace}:item:{cache_key}"

    @classmethod
    def _build_item_cache_key(
            cls,
            keyword: Optional[str],
            media_type: Optional[str],
            year: Optional[str] = None,
            season: Optional[int] = None,
            music_type: Optional[str] = None,
    ) -> Optional[str]:
        """
        构造共享识别项的Redis缓存键。
        """
        cache_key = cls._build_cache_key(
            keyword=keyword,
            media_type=media_type,
            year=year,
            season=season,
            music_type=music_type,
        )
        return cache_key

    @staticmethod
    def _normalize_keyword(keyword: Optional[str]) -> str:
        """
        规范化关键字，避免大小写和连续空白导致同一条记录出现多份
        """
        if not keyword:
            return ""
        return re.sub(r"\s+", " ", str(keyword)).strip().lower()

    @staticmethod
    def _normalize_year(year: Optional[str]) -> Optional[str]:
        """
        规范化年份
        """
        if year is None:
            return None
        year_text = str(year).strip()
        return year_text or None

    @staticmethod
    def _normalize_media_type(media_type: Optional[str]) -> Optional[str]:
        """
        统一媒体类型，兼容中文和 agent 风格的传参
        """
        if not media_type:
            return None
        normalized = str(media_type).strip().lower()
        if normalized in {"movie", "电影"}:
            return "movie"
        if normalized in {"tv", "电视剧"}:
            return "tv"
        if normalized in {"music", "音乐"}:
            return "music"
        return None

    @classmethod
    def _normalize_season(
            cls, media_type: Optional[str], season: Optional[int]
    ) -> Optional[int]:
        """
        电影不记录季信息，电视剧季号统一为非负整数
        """
        if cls._normalize_media_type(media_type) != "tv":
            return None
        if season in (None, ""):
            return None
        try:
            season_value = int(season)
        except (TypeError, ValueError):
            return None
        return season_value if season_value >= 0 else None

    @classmethod
    def _normalize_music_type(
            cls,
            media_type: Optional[str],
            music_type: Optional[str],
    ) -> Optional[str]:
        """规范化音乐实体类型；旧客户端未传时按自动识别的单曲语义兼容。"""
        if cls._normalize_media_type(media_type) != "music":
            return None
        if music_type in (None, ""):
            return "recording"
        normalized = str(music_type).strip().lower()
        return normalized if normalized in cls._music_entity_types else None

    @classmethod
    def _build_cache_key(
            cls,
            keyword: Optional[str],
            media_type: Optional[str],
            year: Optional[str] = None,
            season: Optional[int] = None,
            music_type: Optional[str] = None,
    ) -> Optional[str]:
        """
        构造缓存主键
        """
        keyword_key = cls._normalize_keyword(keyword)
        type_key = cls._normalize_media_type(media_type)
        if not keyword_key or not type_key:
            return None
        year_key = cls._normalize_year(year) or ""
        normalized_season = cls._normalize_season(type_key, season)
        season_key = "" if normalized_season is None else str(normalized_season)
        cache_key = f"{keyword_key}|{type_key}|{year_key}|{season_key}"
        normalized_music_type = cls._normalize_music_type(type_key, music_type)
        if type_key == "music" and not normalized_music_type:
            return None
        if normalized_music_type:
            cache_key = f"{cache_key}|{normalized_music_type}"
        return cache_key

    @classmethod
    def _build_legacy_music_cache_key(
            cls,
            keyword: Optional[str],
            year: Optional[str] = None,
    ) -> Optional[str]:
        """构造旧版无实体维度的音乐缓存键，仅用于兼容读取历史单曲记录。"""
        keyword_key = cls._normalize_keyword(keyword)
        if not keyword_key:
            return None
        return f"{keyword_key}|music|{cls._normalize_year(year) or ''}|"

    @classmethod
    def _normalize_item_dict(
            cls,
            item: dict[str, Any],
            *,
            allow_legacy_identity: bool = False,
    ) -> Optional[dict[str, Any]]:
        """
        规范化共享识别项；旧专用 ID 只允许在 Redis 存量读取边界转换。
        """
        keyword = str(item.get("keyword") or "").strip()
        media_type = cls._normalize_media_type(item.get("type"))
        cache_key = cls._build_cache_key(
            keyword=keyword,
            media_type=media_type,
            year=item.get("year"),
            season=item.get("season"),
            music_type=item.get("music_type"),
        )
        if not cache_key:
            return None

        season = cls._normalize_season(media_type, item.get("season"))
        music_type = cls._normalize_music_type(media_type, item.get("music_type"))
        if media_type == "music" and not music_type:
            return None
        title = item.get("title")
        identity_resolver = (
            resolve_legacy_media_identity
            if allow_legacy_identity else resolve_media_identity
        )
        media_source, media_id = identity_resolver(item)
        if not media_source or not media_id:
            return None

        return {
            "keyword": keyword,
            "type": media_type,
            "year": cls._normalize_year(item.get("year")),
            "season": season,
            "media_source": str(media_source),
            "media_id": media_id,
            "music_type": music_type,
            "title": str(title).strip() if title else None,
            "created_at": item.get("created_at"),
            "updated_at": item.get("updated_at"),
        }

    @staticmethod
    def _serialize_item(item: dict[str, Any]) -> str:
        """
        序列化共享识别项
        """
        return json.dumps(item, ensure_ascii=False, separators=(",", ":"))

    @staticmethod
    def _deserialize_item(payload: Optional[str]) -> Optional[dict[str, Any]]:
        """
        反序列化共享识别项
        """
        if not payload:
            return None

        try:
            item = json.loads(payload)
        except Exception as err:
            logger.warning(f"解析共享媒体识别缓存失败: {err}")
            return None

        return item if isinstance(item, dict) else None

    async def start(self):
        """
        启动共享媒体识别服务
        """
        if self._started:
            return

        self._started = True

    async def stop(self):
        """
        停止共享媒体识别服务
        """
        self._started = False

    @staticmethod
    def _merge_item(existing: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
        """
        合并共享识别项，新值优先，空值不覆盖已有值
        """
        merged = dict(existing)
        for key, value in incoming.items():
            if value not in (None, "", [], {}):
                merged[key] = value
        return merged

    @staticmethod
    def _is_redundant_write(
            existing: Optional[dict[str, Any]],
            incoming: dict[str, Any],
    ) -> bool:
        """
        判断同一缓存键的新上报是否未改变核心媒体身份且未补全缺失标题。

        仅比对规范化的 media_source、media_id 以及标题是否从空变非空，
        避免 keyword 大小写/空白差异或跨语言 title 变化触发无效 Redis 覆写。
        """
        if not existing:
            return False
        if (
                existing.get("media_source") != incoming.get("media_source")
                or existing.get("media_id") != incoming.get("media_id")
        ):
            return False
        return not (incoming.get("title") and not existing.get("title"))

    async def _get_item(self, cache_key: Optional[str]) -> Optional[dict[str, Any]]:
        """
        按缓存键读取共享识别项
        """
        if not cache_key:
            return None

        redis = get_redis()
        item_key = self._item_key(cache_key)
        raw_item = await redis.get(item_key)
        stored_item = self._deserialize_item(raw_item)
        if not stored_item:
            return None
        normalized_item = self._normalize_item_dict(
            stored_item,
            allow_legacy_identity=True,
        )
        if not normalized_item:
            return None
        if normalized_item != stored_item:
            await redis.set(item_key, self._serialize_item(normalized_item))
        return normalized_item

    async def upsert(self, item: MediaRecognizeShareItem) -> dict[str, Any]:
        """
        新增或更新共享识别记录；核心媒体身份无变化且未补全缺失标题时跳过 Redis 写入。
        """
        media_source, media_id = item.media_source, item.media_id
        if not media_source or not media_id:
            return {"code": 1, "message": "媒体来源和媒体ID必须同时有效"}

        keyword = str(item.keyword or "").strip()
        keyword_key = self._normalize_keyword(keyword)
        media_type = self._normalize_media_type(item.type)
        if not keyword_key or not media_type:
            return {"code": 1, "message": "关键字或媒体类型无效"}

        year = self._normalize_year(item.year)
        season = self._normalize_season(media_type, item.season)
        music_type = self._normalize_music_type(media_type, item.music_type)
        if media_type == "music" and not music_type:
            return {"code": 1, "message": "关键字或媒体类型无效"}

        season_key = "" if season is None else str(season)
        cache_key = f"{keyword_key}|{media_type}|{year or ''}|{season_key}"
        if music_type:
            cache_key = f"{cache_key}|{music_type}"

        title = str(item.title).strip() if item.title else None
        normalized_item = {
            "keyword": keyword,
            "type": media_type,
            "year": year,
            "season": season,
            "media_source": str(media_source),
            "media_id": media_id,
            "music_type": music_type,
            "title": title,
            "created_at": item.created_at,
            "updated_at": item.updated_at,
        }

        existing = await self._get_item(cache_key)
        if self._is_redundant_write(existing, normalized_item):
            return {
                "code": 0,
                "message": "success",
                "data": {"item": build_legacy_media_identity(existing)},
            }

        redis = get_redis()
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        normalized_item["created_at"] = (existing or {}).get("created_at") or now
        normalized_item["updated_at"] = now
        merged_item = (
            self._merge_item(existing, normalized_item)
            if existing is not None
            else normalized_item
        )

        await redis.set(self._item_key(cache_key), self._serialize_item(merged_item))

        return {
            "code": 0,
            "message": "success",
            "data": {"item": build_legacy_media_identity(merged_item)},
        }

    async def query(
            self,
            keyword: str,
            media_type: Optional[str] = None,
            year: Optional[str] = None,
            season: Optional[int] = None,
            music_type: Optional[str] = None,
    ) -> dict[str, Any]:
        """
        查询共享识别记录
        """
        keyword_key = self._normalize_keyword(keyword)
        if not keyword_key:
            return {"code": 1, "message": "关键字不能为空"}

        type_key = self._normalize_media_type(media_type)
        if not type_key:
            return {"code": 1, "message": "媒体类型不能为空"}

        year_key = self._normalize_year(year)
        season_key = self._normalize_season(type_key, season)
        music_type_key = self._normalize_music_type(type_key, music_type)
        if type_key == "music" and not music_type_key:
            return {"code": 1, "message": "音乐实体类型无效"}
        exact_key = self._build_item_cache_key(
            keyword=keyword_key,
            media_type=type_key,
            year=year_key,
            season=season_key,
            music_type=music_type_key,
        )
        item = await self._get_item(exact_key)
        if not item and type_key == "music" and music_type_key == "recording":
            item = await self._get_item(
                self._build_legacy_music_cache_key(keyword_key, year_key)
            )
        if not item:
            return {"code": 1, "message": "未找到共享识别记录"}

        if type_key == "music" and not item.get("music_type"):
            item = {**item, "music_type": music_type_key}

        return {
            "code": 0,
            "message": "success",
            "data": {"item": build_legacy_media_identity(item)},
        }


media_recognize_share_service = MediaRecognizeShareService()
