"""Свои картинки оверлея «Звёздочка» (docs/overlays.md): /api/user/overlay/star-images.

Загрузка — платная функция бустеров (флаг «Подписан», docs/boosty.md). Гейт,
потолок хранимых и конвертация в WebP — в services/overlay_images.py; здесь —
авторизация сессией и рейт-лимит, чтобы связка «удалить → залить» не крутила
конвертацию и S3. Список картинок рендерится в /panel/overlays сервером.
"""

import logging
from typing import Annotated
from uuid import UUID

from dependency_injector.wiring import Provide, inject
from fastapi import APIRouter, Depends, File, HTTPException, Path, Security, UploadFile

from container import Container
from database.models import User
from routers.helpers import enforce_rate_limit
from routers.security_helpers import user_auth
from schemas.api import BoolResponseSchema, UUIDResponseSchema
from services.cache import Cache
from services.overlay_images import MAX_UPLOAD_BYTES, StarImageError, StarImageService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/overlay/star-images", tags=["Star overlay images"])

# Загрузок за окно (секунд) на пользователя.
UPLOAD_RATE_LIMIT = (5, 10 * 60)


@router.post("", status_code=201)
@inject
async def upload_star_image(
    user: Annotated[User, Security(user_auth)],
    cache: Annotated[Cache, Depends(Provide[Container.cache])],
    star_images: Annotated[StarImageService, Depends(Provide[Container.star_images])],
    file: Annotated[UploadFile, File()],
) -> UUIDResponseSchema:
    """Загрузить свою картинку (multipart, поле ``file``); ответ — uuid для ссылки оверлея.

    403 — нет флага «Подписан», 409 — хранится максимум, 413/415 — файл не прошёл
    проверки, 429 — слишком много загрузок подряд.
    """
    limit, window_s = UPLOAD_RATE_LIMIT
    if not await enforce_rate_limit(cache, f"star_image_upload:{user.id}", limit=limit, window_s=window_s):
        raise HTTPException(429, f"Слишком много загрузок подряд — не больше {limit} за {window_s // 60} минут.")
    # Размер известен до чтения тела: слишком большой файл в память не тянем.
    if file.size is not None and file.size > MAX_UPLOAD_BYTES:
        raise HTTPException(413, f"Файл слишком большой — максимум {MAX_UPLOAD_BYTES // (1024 * 1024)} МБ.")
    try:
        image_id = await star_images.save(user, await file.read())
    except StarImageError as exc:
        raise HTTPException(exc.status, exc.message) from None
    return UUIDResponseSchema(id=image_id)


@router.delete("/{image_id}")
@inject
async def delete_star_image(
    user: Annotated[User, Security(user_auth)],
    star_images: Annotated[StarImageService, Depends(Provide[Container.star_images])],
    image_id: Annotated[UUID, Path()],
) -> BoolResponseSchema:
    """Удалить свою картинку; чужая или уже удалённая — 404. Оверлей с ней рисует звёздочку."""
    if not await star_images.delete(user.id, image_id):
        raise HTTPException(404, "Image not found")
    return BoolResponseSchema(result=True)
