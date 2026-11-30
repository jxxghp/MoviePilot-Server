"""
共享媒体识别相关API路由
"""
from fastapi import APIRouter, Response

from app.schemas.models import MediaRecognizeShareItem
from app.services.media_recognize_share import media_recognize_share_service

router = APIRouter()

# 与后台删除共享识别缓存承诺的 10 分钟公共代理缓存窗口对齐。
_RECOGNIZE_SHARE_HIT_CACHE_CONTROL = "public, max-age=600, stale-while-revalidate=60"
_RECOGNIZE_SHARE_MISS_CACHE_CONTROL = "public, max-age=60"
_RECOGNIZE_SHARE_INVALID_CACHE_CONTROL = "public, max-age=600"
_RECOGNIZE_SHARE_NOT_FOUND_MESSAGE = "未找到共享识别记录"


@router.post("/share")
async def upsert_media_recognize_share(item: MediaRecognizeShareItem):
    """
    新增或更新共享媒体识别记录
    """
    return await media_recognize_share_service.upsert(item)


@router.get("/share")
async def query_media_recognize_share(
        response: Response,
        keyword: str,
        type: str = None,
        year: str = None,
        season: int = None,
        music_type: str = None,
):
    """
    查询共享媒体识别记录，并按结果类型下发分级代理缓存策略。
    """
    result = await media_recognize_share_service.query(
        keyword=keyword,
        media_type=type,
        year=year,
        season=season,
        music_type=music_type,
    )
    if result.get("code") == 0:
        response.headers["Cache-Control"] = _RECOGNIZE_SHARE_HIT_CACHE_CONTROL
    elif result.get("message") == _RECOGNIZE_SHARE_NOT_FOUND_MESSAGE:
        response.headers["Cache-Control"] = _RECOGNIZE_SHARE_MISS_CACHE_CONTROL
    else:
        response.headers["Cache-Control"] = _RECOGNIZE_SHARE_INVALID_CACHE_CONTROL
    return result
