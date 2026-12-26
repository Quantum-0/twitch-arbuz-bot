"""Обогащение клипов данными Twitch для поста: логин автора, категория, название стрима.

Отдельный модуль, чтобы поллер и скрипт бэкфилла собирали одинаковый ``meta``
для журнала доставок. Кэш in-process — по экземпляру (у поллера один).
Любая ошибка Twitch не блокирует запись: пост уйдёт без соответствующей строки.
"""

from __future__ import annotations

import logging
import time
from typing import Any

import httpx

from config import settings
from services.live_instrumentation import twitch_http_client

logger = logging.getLogger(__name__)

_USERS_URL = "https://api.twitch.tv/helix/users"
_GAMES_URL = "https://api.twitch.tv/helix/games"
_VIDEOS_URL = "https://api.twitch.tv/helix/videos"
# Helix принимает до 100 id за запрос.
_BATCH = 100
_NAME_TTL = 24 * 3600
_VIDEO_TTL = 3600
_MAX_CACHE = 5000


class ClipsMetaResolver:
    """Достаёт из Twitch то, чего нет в ответе Get Clips. Один экземпляр на сервис."""

    def __init__(self) -> None:
        # «<kind>:<twitch_id>» → (значение, до какого момента валидно); пустая строка —
        # «Twitch не знает такой id», чтобы не переспрашивать на каждом опросе.
        self._cache: dict[str, tuple[str, float]] = {}

    async def resolve_clips(self, access_token: str, clips: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """``clip_id`` → ``meta`` для журнала. Только удачные ответы попадают в кэш:
        при сбое Twitch строка остаётся без логина/категории и уточнится при повторе."""
        creator_ids = {str(clip["creator_id"]) for clip in clips if clip.get("creator_id")}
        game_ids = {str(clip["game_id"]) for clip in clips if clip.get("game_id")}
        video_ids = {str(clip["video_id"]) for clip in clips if clip.get("video_id")}

        await self._load(access_token, "u", creator_ids, _USERS_URL, "login", _NAME_TTL)
        await self._load(access_token, "g", game_ids, _GAMES_URL, "name", _NAME_TTL)
        # Название стрима — это название VOD, из которого сделан клип; VOD мог быть удалён.
        await self._load(access_token, "v", video_ids, _VIDEOS_URL, "title", _VIDEO_TTL)

        metas: dict[str, dict[str, Any]] = {}
        for clip in clips:
            video_id = str(clip["video_id"]) if clip.get("video_id") else None
            offset = clip.get("vod_offset")
            metas[str(clip["id"])] = {
                "creator_login": self._get("u", str(clip["creator_id"]) if clip.get("creator_id") else None),
                "broadcaster_name": clip.get("broadcaster_name"),
                "game_name": self._get("g", str(clip["game_id"]) if clip.get("game_id") else None),
                "duration": clip.get("duration"),
                "video_id": video_id,
                # Смещение в записи Twitch отдаёт с задержкой — кнопка «Момент в VOD» не всегда есть.
                "vod_offset": offset if isinstance(offset, int) else None,
                "stream_title": self._get("v", video_id),
                "language": clip.get("language"),
            }
        return metas

    async def _load(
        self,
        access_token: str,
        kind: str,
        ids: set[str],
        url: str,
        field: str,
        ttl: int,
    ) -> None:
        missing = sorted(item_id for item_id in ids if not self._has(kind, item_id))
        for start in range(0, len(missing), _BATCH):
            batch = missing[start : start + _BATCH]
            found: dict[str, str] = {}
            try:
                async with twitch_http_client(timeout=15) as client:
                    response = await client.get(
                        url,
                        params=[("id", item_id) for item_id in batch],
                        headers={
                            "Authorization": f"Bearer {access_token}",
                            "Client-Id": settings.twitch.client_id,
                        },
                    )
                if not response.is_success:
                    logger.warning(
                        "Twitch %s error: status=%s, body=%s",
                        url.rsplit("/", 1)[-1],
                        response.status_code,
                        response.text[:300],
                    )
                    continue
                found = {str(item["id"]): str(item.get(field) or "") for item in response.json().get("data", [])}
            except (httpx.HTTPError, ValueError, KeyError, TypeError):
                logger.warning("Twitch %s: запрос не удался", url, exc_info=True)
                continue
            # Не найденные id тоже запоминаем — пустой строкой.
            for item_id in batch:
                self._put(kind, item_id, found.get(item_id, ""), ttl)

    def _has(self, kind: str, item_id: str) -> bool:
        hit = self._cache.get(f"{kind}:{item_id}")
        return hit is not None and time.monotonic() < hit[1]

    def _get(self, kind: str, item_id: str | None) -> str | None:
        if not item_id:
            return None
        hit = self._cache.get(f"{kind}:{item_id}")
        if hit is None or time.monotonic() >= hit[1]:
            return None
        return hit[0] or None

    def _put(self, kind: str, item_id: str, value: str, ttl: int) -> None:
        if len(self._cache) >= _MAX_CACHE:
            self._cache.clear()
        self._cache[f"{kind}:{item_id}"] = (value, time.monotonic() + ttl)
