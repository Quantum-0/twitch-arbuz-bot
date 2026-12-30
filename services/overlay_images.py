"""Свои картинки оверлея «Звёздочка» (docs/overlays.md): загрузка, хранение, раздача.

Платная функция бустеров — гейт по флагу «Подписан» (``BoostyService.flags``,
docs/boosty.md): без него загрузка закрыта, а свои картинки не показываются —
оверлей рисует дефолтную звёздочку. Удаление остаётся: свои файлы пользователь
может убрать и после окончания подписки.

Загруженный файл приводится к WebP не больше ``OUTPUT_SIDE``×``OUTPUT_SIDE``
(статичные — без потерь, анимированные GIF/WebP — кадрами) и хранится в S3 по
ключу ``star-images/{id}.webp``. Строка ``star_images`` нужна для потолка (не
больше ``MAX_IMAGES_PER_USER`` на пользователя) и проверки владельца; uuid
в ссылке оверлея — её ``id``.
"""

import asyncio
import io
import logging
import uuid
import warnings
from collections.abc import Callable

import sqlalchemy as sa
from PIL import Image, ImageOps, ImageSequence, UnidentifiedImageError
from sqlalchemy.ext.asyncio import AsyncSession

from database.models import StarImage, User
from schemas.enums import FileStorageDir
from services.boosty import BoostyService
from services.s3 import FileNotExistError, FileStorage

logger = logging.getLogger(__name__)

MAX_IMAGES_PER_USER = 10
MAX_UPLOAD_BYTES = 5 * 1024 * 1024
# Готовый файл: сторона в пикселях; тяжелее оверлей всё равно не покажет.
OUTPUT_SIDE = 256
# Исходник: статичный декодируется одним куском, анимированный — по кадру, поэтому меньше.
MAX_STATIC_SIDE = 4096
MAX_ANIMATED_SIDE = 1024
MAX_FRAMES = 100
# Потолок готового анимированного файла — редкая гифка «всё кадром в движении».
MAX_OUTPUT_BYTES = 3 * 1024 * 1024
# Длительность кадра, если исходник её не задал (у GIF бывает 0).
DEFAULT_FRAME_MS = 100
SOURCE_FORMATS = ("PNG", "JPEG", "WEBP", "GIF")


class StarImageError(Exception):
    """Ошибка своих картинок; ``status`` и текст уходят в ответ API как ``detail``."""

    status = 400
    message = ""

    def __init__(self, message: str | None = None) -> None:
        super().__init__(message or self.message)
        self.message = message or self.message


class StarImageForbidden(StarImageError):
    status = 403
    message = "Свои картинки доступны только подписчикам на Boosty."


class StarImageLimitReached(StarImageError):
    status = 409
    message = f"Хранится не больше {MAX_IMAGES_PER_USER} картинок — сначала удалите лишнюю."


class StarImageRejected(StarImageError):
    """Файл не принят: размер, формат, содержимое."""

    status = 415


def object_key(image_id: uuid.UUID) -> str:
    """Ключ в S3; каталог — тот же, что раздаёт ``GET /files/{dir}/{id}`` (routers/web/file_storage.py)."""
    return f"{FileStorageDir.STAR_IMAGES}/{image_id}.webp"


def _open_source(data: bytes) -> Image.Image:
    """Открыть файл и проверить по заголовку: размер, формат, число кадров, пиксели."""
    if len(data) > MAX_UPLOAD_BYTES:
        raise StarImageRejected(f"Файл слишком большой — максимум {MAX_UPLOAD_BYTES // (1024 * 1024)} МБ.")
    try:
        # Бомба (архив, раскрывающийся в гигабайды пикселей) — отказ, а не предупреждение в лог.
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            source = Image.open(io.BytesIO(data))
    except (UnidentifiedImageError, OSError, SyntaxError, Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise StarImageRejected("Это не картинка или файл повреждён.") from None
    if source.format not in SOURCE_FORMATS:
        raise StarImageRejected("Поддерживаются только PNG, JPEG, WebP и GIF.")
    if getattr(source, "n_frames", 1) > MAX_FRAMES:
        raise StarImageRejected(f"Слишком длинная анимация — максимум {MAX_FRAMES} кадров.")
    # Статичный декодируется одним куском, анимированный — по кадру: потолок стороны разный.
    max_side = MAX_ANIMATED_SIDE if getattr(source, "is_animated", False) else MAX_STATIC_SIDE
    if max(source.size) > max_side:
        what = "Кадр анимации" if max_side == MAX_ANIMATED_SIDE else "Картинка"
        raise StarImageRejected(f"{what} слишком большой — максимум {max_side}×{max_side}.")
    return source


def _render_frames(source: Image.Image) -> tuple[list[Image.Image], list[int]]:
    """Все кадры в RGBA не больше ``OUTPUT_SIDE`` по стороне и их длительности в мс."""
    frames: list[Image.Image] = []
    durations: list[int] = []
    try:
        for frame in ImageSequence.Iterator(source):
            # Длительность кадра WebP-исходника появляется только после декода кадра.
            frame.load()
            durations.append(int(frame.info.get("duration") or DEFAULT_FRAME_MS))
            # Фото с телефона повёрнуты метаданными: поворачиваем один раз, метаданные не переносим.
            if source.format == "JPEG":
                frame = ImageOps.exif_transpose(frame)
            rgba = frame.convert("RGBA")
            rgba.thumbnail((OUTPUT_SIDE, OUTPUT_SIDE), Image.Resampling.LANCZOS)
            frames.append(rgba)
    except (OSError, ValueError, SyntaxError) as exc:
        raise StarImageRejected("Файл повреждён или не декодируется.") from exc
    return frames, durations


def prepare_image(data: bytes) -> bytes:
    """Файл пользователя → WebP не больше ``OUTPUT_SIDE``×``OUTPUT_SIDE``.

    Синхронная и тяжёлая (декод, ресайз, кодек): вызывать только в потоке
    (``asyncio.to_thread``), иначе встанет событийный цикл.
    """
    source = _open_source(data)
    frames, durations = _render_frames(source)
    output = io.BytesIO()
    if len(frames) > 1:
        frames[0].save(
            output,
            "WEBP",
            save_all=True,
            append_images=frames[1:],
            duration=durations,
            loop=0,
            quality=90,
            method=4,
        )
    else:
        frames[0].save(output, "WEBP", lossless=True, method=6)
    result = output.getvalue()
    if len(result) > MAX_OUTPUT_BYTES:
        raise StarImageRejected("Анимация слишком тяжёлая — сократите число кадров или размер картинки.")
    return result


class StarImageService:
    """Свои картинки: загрузка, удаление, чтение с гейтом «Подписан»."""

    def __init__(self, db_session_factory: Callable[[], AsyncSession], s3: FileStorage, boosty: BoostyService) -> None:
        self._db = db_session_factory
        self._s3 = s3
        self._boosty = boosty

    async def can_use(self, user_id: int) -> bool:
        """Флаг «Подписан» — единственная проверка платной функции (docs/boosty.md)."""
        return (await self._boosty.flags(user_id)).is_subscribed

    async def list_ids(self, user_id: int) -> list[uuid.UUID]:
        """Свои картинки пользователя по времени загрузки, старые в начале."""
        async with self._db() as session:
            return list(
                (
                    await session.scalars(
                        sa.select(StarImage.id)
                        .where(StarImage.user_id == user_id)
                        .order_by(StarImage.created_at, StarImage.id)
                    )
                ).all()
            )

    async def save(self, user: User, data: bytes) -> uuid.UUID:
        """Принять файл: гейт, конвертация, S3, строка с атомарным потолком."""
        if not await self.can_use(user.id):
            raise StarImageForbidden
        # Предпроверка потолка — до тяжёлой конвертации; обязательная — ниже, под блокировкой.
        async with self._db() as session:
            if await self._stored_count(session, user.id) >= MAX_IMAGES_PER_USER:
                raise StarImageLimitReached
        webp = await asyncio.to_thread(prepare_image, data)
        image_id = uuid.uuid4()
        key = object_key(image_id)
        # Файл первым: строка без файла — сломанный пункт в панели; файл без строки безвреден.
        await self._s3.put_object(key, webp)
        try:
            async with self._db() as session:
                # Потолок атомарный: параллельные загрузки одного пользователя выстраиваются
                # блокировкой его строки, иначе обе видят 9 и сохраняют 11-ю.
                await session.execute(sa.select(User.id).where(User.id == user.id).with_for_update())
                if await self._stored_count(session, user.id) >= MAX_IMAGES_PER_USER:
                    raise StarImageLimitReached
                session.add(StarImage(id=image_id, user_id=user.id))
                await session.commit()
        except Exception:
            await self._delete_object_quietly(key)
            raise
        logger.info("Star image saved user_id=%s image_id=%s bytes=%s", user.id, image_id, len(webp))
        return image_id

    async def delete(self, user_id: int, image_id: uuid.UUID) -> bool:
        """Удалить свою картинку (чужая — как несуществующая); ``False`` — её уже нет.

        Гейта нет намеренно: убрать свои файлы можно и после окончания подписки.
        Оверлей со ссылкой на удалённую картинку рисует дефолтную звёздочку.
        """
        async with self._db() as session:
            deleted_id = (
                await session.execute(
                    sa.delete(StarImage)
                    .where(StarImage.id == image_id, StarImage.user_id == user_id)
                    .returning(StarImage.id)
                )
            ).scalar_one_or_none()
            await session.commit()
        if deleted_id is None:
            return False
        await self._delete_object_quietly(object_key(image_id))
        logger.info("Star image deleted user_id=%s image_id=%s", user_id, image_id)
        return True

    async def resolve(self, channel_id: int, image_id: uuid.UUID) -> uuid.UUID | None:
        """uuid своей картинки для ссылки оверлея канала или ``None`` — рисовать звёздочку.

        Картинка обязана принадлежать владельцу канала (чужую по uuid не покажем),
        и владелец должен быть «Подписан»: иначе ссылка с ``image=<uuid>``
        рендерится как ``image=star``.
        """
        async with self._db() as session:
            row = (
                await session.execute(
                    sa.select(StarImage.id, StarImage.user_id)
                    .join(User, User.id == StarImage.user_id)
                    .where(StarImage.id == image_id, User.twitch_id == str(channel_id))
                )
            ).one_or_none()
        if row is None or not await self.can_use(row.user_id):
            return None
        return row.id

    async def read(self, image_id: uuid.UUID) -> bytes | None:
        """Файл своей картинки; ``None`` — нет строки, флаг выключен или файла нет в S3."""
        async with self._db() as session:
            owner_id = await session.scalar(sa.select(StarImage.user_id).where(StarImage.id == image_id))
        if owner_id is None or not await self.can_use(owner_id):
            return None
        try:
            return await self._s3.get_object(object_key(image_id))
        except FileNotExistError:
            return None

    async def _delete_object_quietly(self, key: str) -> None:
        try:
            await self._s3.delete_object(key)
        except Exception:
            # Файл-сирота в S3: убрать руками, поэтому error (уйдёт в GlitchTip).
            logger.error("Star image object left in S3 key=%s", key, exc_info=True)

    @staticmethod
    async def _stored_count(session: AsyncSession, user_id: int) -> int:
        return (
            await session.scalar(sa.select(sa.func.count()).select_from(StarImage).where(StarImage.user_id == user_id))
        ) or 0
