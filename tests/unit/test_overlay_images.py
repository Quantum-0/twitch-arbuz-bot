# ruff: noqa: S101, ARG001, ARG002

"""Свои картинки оверлея «Звёздочка» (services/overlay_images.py): конвертация файлов в WebP ≤ 256×256
(статичные и анимированные), отказы по лимитам; сервис — гейт «Подписан», атомарный потолок
10 картинок, удаление без гейта, раздача с гейтом."""

import asyncio
import io
import struct
import time
import zlib
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from PIL import Image, ImageDraw, ImageSequence
from sqlalchemy.ext.asyncio import AsyncSession

from database.models import BoostySupporter, StarImage, User
from services import overlay_images
from services.boosty import BoostyService
from services.overlay_images import (
    DEFAULT_FRAME_MS,
    MAX_FRAMES,
    MAX_IMAGES_PER_USER,
    MAX_STATIC_SIDE,
    MAX_UPLOAD_BYTES,
    StarImageForbidden,
    StarImageLimitReached,
    StarImageRejected,
    StarImageService,
    object_key,
    prepare_image,
)
from services.s3 import FileNotExistError
from tests.unit.fixtures.fake_redis import session_factory
from tests.unit.test_pants_service import add_site_user

TRANSPARENT = (0, 0, 0, 0)


# ── Исходные файлы ──────────────────────────────────────────────────────────


def png(size=(600, 400), color=(255, 0, 0, 255)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", size, color).save(buf, "PNG")
    return buf.getvalue()


def jpeg(size=(800, 600), exif_orientation=None) -> bytes:
    image = Image.new("RGB", size, (10, 200, 10))
    buf = io.BytesIO()
    if exif_orientation is None:
        image.save(buf, "JPEG")
    else:
        exif = image.getexif()
        exif[0x0112] = exif_orientation
        image.save(buf, "JPEG", exif=exif)
    return buf.getvalue()


def moving_frames(count: int, size=(300, 200)) -> list[Image.Image]:
    """Прозрачные кадры с растущим прямоугольником — как стикер в движении."""
    result = []
    for i in range(count):
        frame = Image.new("RGBA", size, TRANSPARENT)
        width = (i + 1) * size[0] // (count + 1)
        ImageDraw.Draw(frame).rectangle((0, size[1] // 4, max(width, 1), size[1] * 3 // 4), fill=(200, 0, 255, 255))
        result.append(frame)
    return result


def gif(count: int = 3, durations=(100, 200, 300), size=(300, 200)) -> bytes:
    buf = io.BytesIO()
    items = moving_frames(count, size)
    items[0].save(buf, "GIF", save_all=True, append_images=items[1:], duration=list(durations), loop=0, disposal=2)
    return buf.getvalue()


def animated_webp(count: int = 3, durations=(120, 240, 60)) -> bytes:
    buf = io.BytesIO()
    items = moving_frames(count)
    items[0].save(buf, "WEBP", save_all=True, append_images=items[1:], duration=list(durations), loop=0, lossless=True)
    return buf.getvalue()


def png_header(width: int, height: int) -> bytes:
    """Подпись PNG + один IHDR: пикселей в файле нет, а размер декодеру уже известен."""
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    chunk = b"IHDR" + ihdr
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", len(ihdr)) + chunk + struct.pack(">I", zlib.crc32(chunk))


def decoded(data: bytes) -> Image.Image:
    return Image.open(io.BytesIO(data))


def frame_durations(data: bytes) -> list[int | None]:
    result = []
    for frame in ImageSequence.Iterator(decoded(data)):
        frame.load()
        result.append(frame.info.get("duration"))
    return result


# ── prepare_image: статичные ────────────────────────────────────────────────


class TestStatic:
    def test_png_is_converted_to_webp_within_256(self):
        result = prepare_image(png())

        image = decoded(result)
        assert image.format == "WEBP"
        assert image.size == (256, 171)  # 600×400 → вписано в 256×256, пропорции сохранены
        assert not image.is_animated
        assert image.convert("RGBA").getpixel((128, 85)) == (255, 0, 0, 255)
        assert result[:4] == b"RIFF"
        assert result[8:12] == b"WEBP"

    def test_alpha_is_preserved(self):
        image = Image.new("RGBA", (128, 128), TRANSPARENT)
        ImageDraw.Draw(image).rectangle((0, 0, 63, 127), fill=(0, 255, 0, 128))
        buf = io.BytesIO()
        image.save(buf, "PNG")

        result = decoded(prepare_image(buf.getvalue())).convert("RGBA")

        assert result.getpixel((100, 40))[3] == 0
        assert result.getpixel((20, 40))[3] == 128

    def test_small_image_is_not_upscaled(self):
        assert decoded(prepare_image(png((64, 48)))).size == (64, 48)

    def test_jpeg_becomes_opaque_rgba(self):
        result = decoded(prepare_image(jpeg()))

        assert result.size == (256, 192)
        assert result.convert("RGBA").getpixel((128, 96))[3] == 255

    def test_webp_source_is_accepted(self):
        source = io.BytesIO()
        Image.new("RGBA", (1000, 1000), (1, 2, 3, 255)).save(source, "WEBP")

        assert decoded(prepare_image(source.getvalue())).size == (256, 256)

    def test_jpeg_exif_orientation_is_applied(self):
        """Фото с телефона повёрнуто метаданными: поворачиваем сами, до уменьшения."""

        result = decoded(prepare_image(jpeg((300, 100), exif_orientation=6)))

        assert result.size == (85, 256)  # 300×100, повёрнутое на 90° → 100×300 → в 256

    def test_fits_wide_and_tall(self):
        assert decoded(prepare_image(png((4096, 16)))).size == (256, 1)
        assert decoded(prepare_image(png((16, 4096)))).size == (1, 256)


# ── prepare_image: анимированные ────────────────────────────────────────────


class TestAnimated:
    def test_gif_becomes_animated_webp_with_durations(self):
        result = prepare_image(gif())

        image = decoded(result)
        assert image.format == "WEBP"
        assert image.is_animated
        assert image.n_frames == 3
        assert image.size == (256, 171)
        assert image.info["loop"] == 0  # крутится бесконечно
        assert frame_durations(result) == [100, 200, 300]

    def test_every_frame_is_resized_and_keeps_transparency(self):
        image = decoded(prepare_image(gif(size=(1024, 1024))))

        for frame in ImageSequence.Iterator(image):
            frame.load()
            rgba = frame.convert("RGBA")
            assert rgba.size == (256, 256)
            assert rgba.getpixel((2, 2))[3] == 0

    def test_zero_duration_falls_back_to_default(self):
        result = prepare_image(gif(durations=(0, 50, 70)))

        assert frame_durations(result) == [DEFAULT_FRAME_MS, 50, 70]

    def test_animated_webp_source_keeps_durations(self):
        """Длительность кадра WebP-исходника появляется только после декода кадра."""

        result = prepare_image(animated_webp())

        assert decoded(result).n_frames == 3
        assert frame_durations(result) == [120, 240, 60]

    def test_single_frame_gif_is_still_webp(self):
        assert not decoded(prepare_image(gif(count=1, durations=(100,)))).is_animated


# ── prepare_image: отказы ───────────────────────────────────────────────────


class TestRejected:
    def test_upload_too_large(self):
        with pytest.raises(StarImageRejected, match="слишком большой"):
            prepare_image(b"0" * (MAX_UPLOAD_BYTES + 1))

    def test_not_an_image(self):
        with pytest.raises(StarImageRejected, match="не картинка"):
            prepare_image(b"definitely not an image")

    def test_unsupported_format(self):
        buf = io.BytesIO()
        Image.new("RGB", (32, 32), (1, 2, 3)).save(buf, "BMP")

        with pytest.raises(StarImageRejected, match="PNG, JPEG, WebP и GIF"):
            prepare_image(buf.getvalue())

    def test_static_image_too_large(self):
        limit = MAX_STATIC_SIDE
        with pytest.raises(StarImageRejected, match=f"Картинка слишком большой — максимум {limit}×{limit}"):
            prepare_image(png((limit + 1, 10)))

    def test_animated_frame_too_large(self):
        with pytest.raises(StarImageRejected, match="Кадр анимации слишком большой"):
            prepare_image(gif(count=2, durations=(100, 100), size=(1025, 20)))

    def test_too_many_frames(self):
        count = MAX_FRAMES + 1
        # Кадры обязаны отличаться: Pillow склеивает одинаковые соседние кадры GIF в один.
        with pytest.raises(StarImageRejected, match=f"максимум {MAX_FRAMES} кадров"):
            prepare_image(gif(count=count, durations=(100,) * count, size=(400, 100)))

    def test_truncated_file(self):
        """Заголовок цел, данные оборваны: ошибка всплывает только при декоде."""
        buf = io.BytesIO()
        Image.effect_noise((200, 200), 50).convert("RGB").save(buf, "PNG")
        data = buf.getvalue()

        with pytest.raises(StarImageRejected, match="Файл повреждён или не декодируется"):
            prepare_image(data[: len(data) // 2])

    def test_decompression_bomb_is_rejected_by_header(self):
        """Огромный PNG без пикселей: размер из заголовка уже бомба — до декода не доходит."""

        with pytest.raises(StarImageRejected, match="не картинка или файл повреждён"):
            prepare_image(png_header(20000, 10000))

    def test_oversized_animation_output(self, monkeypatch):
        monkeypatch.setattr(overlay_images, "MAX_OUTPUT_BYTES", 50)

        with pytest.raises(StarImageRejected, match="слишком тяжёлая"):
            prepare_image(gif())


# ── Сервис ──────────────────────────────────────────────────────────────────


class World:
    def __init__(self, db_session, test_user) -> None:
        self.db = db_session
        self.user = test_user
        self.s3 = SimpleNamespace(
            put_object=AsyncMock(),
            get_object=AsyncMock(return_value=b"webp-bytes"),
            delete_object=AsyncMock(),
        )
        self.flags = AsyncMock(return_value=SimpleNamespace(is_subscribed=True))
        self.service = StarImageService(
            db_session_factory=session_factory(db_session),
            s3=self.s3,
            boosty=SimpleNamespace(flags=self.flags),
        )

    async def stored_ids(self, user_id: int | None = None) -> list[UUID]:
        owner = self.user.id if user_id is None else user_id
        rows = await self.db.execute(sa.select(StarImage.id).where(StarImage.user_id == owner))
        return list(rows.scalars())

    async def seed(self, count: int, user_id: int | None = None) -> list[UUID]:
        """Строки картинок с разными ``created_at`` (в одном транзакте ``now()`` одинаков)."""
        owner = self.user.id if user_id is None else user_id
        ids = [uuid4() for _ in range(count)]
        self.db.add_all(
            [
                StarImage(id=image_id, user_id=owner, created_at=datetime(2026, 1, 1, 0, index))
                for index, image_id in enumerate(ids)
            ]
        )
        await self.db.flush()
        return ids


@pytest.fixture
def world(db_session, test_user) -> World:
    return World(db_session, test_user)


async def other_user_id(db_session, login: str) -> int:
    await add_site_user(db_session, 777, login)
    return (await db_session.execute(sa.select(User.id).where(User.login_name == login))).scalar_one()


class TestSave:
    async def test_forbidden_without_subscription(self, world):
        world.flags.return_value = SimpleNamespace(is_subscribed=False)

        with pytest.raises(StarImageForbidden):
            await world.service.save(world.user, png())

        world.s3.put_object.assert_not_awaited()
        assert await world.stored_ids() == []

    async def test_saves_file_to_s3_and_row_to_db(self, world):
        image_id = await world.service.save(world.user, png((64, 64)))

        assert await world.stored_ids() == [image_id]
        key, data = world.s3.put_object.await_args.args
        assert key == object_key(image_id) == f"star-images/{image_id}.webp"
        assert decoded(data).format == "WEBP"

    async def test_rejected_file_leaves_no_trace(self, world):
        with pytest.raises(StarImageRejected):
            await world.service.save(world.user, b"not an image")

        world.s3.put_object.assert_not_awaited()
        assert await world.stored_ids() == []

    async def test_limit_is_checked_before_conversion(self, world):
        await world.seed(MAX_IMAGES_PER_USER)

        with pytest.raises(StarImageLimitReached):
            await world.service.save(world.user, b"not an image")  # дошло бы до StarImageRejected

        world.s3.put_object.assert_not_awaited()

    async def test_concurrent_upload_hitting_limit_cleans_s3(self, world):
        """Потолок держится под блокировкой строки пользователя: пока наша конвертация шла,
        «параллельная загрузка» заняла последнее место — файл убирается, строка не пишется."""
        await world.seed(MAX_IMAGES_PER_USER - 1)

        async def racing_put(key: str, data: bytes) -> None:
            world.db.add(StarImage(user_id=world.user.id))
            await world.db.flush()

        world.s3.put_object.side_effect = racing_put

        with pytest.raises(StarImageLimitReached):
            await world.service.save(world.user, png((16, 16)))

        assert len(await world.stored_ids()) == MAX_IMAGES_PER_USER
        world.s3.delete_object.assert_awaited_once()
        assert world.s3.delete_object.await_args.args[0].startswith("star-images/")

    async def test_s3_failure_leaves_no_row(self, world):
        world.s3.put_object.side_effect = ConnectionError("s3 down")

        with pytest.raises(ConnectionError):
            await world.service.save(world.user, png((16, 16)))

        assert await world.stored_ids() == []


class TestLimitAcrossConnections:
    """Потолок на настоящих двух соединениях (тест выше подменяет гонку внутри одной сессии):
    ``SELECT … FOR UPDATE`` держит строку пользователя, пока первая загрузка не закоммитится;
    вторая ждёт блокировку, а сняв её, видит уже занятое последнее место."""

    async def test_parallel_upload_waits_for_row_lock_and_hits_limit(self, test_engine, monkeypatch):
        def factory() -> AsyncSession:
            return AsyncSession(bind=test_engine, expire_on_commit=False)

        s3 = SimpleNamespace(put_object=AsyncMock(), get_object=AsyncMock(), delete_object=AsyncMock())
        service = StarImageService(
            db_session_factory=factory,
            s3=s3,
            boosty=SimpleNamespace(flags=AsyncMock(return_value=SimpleNamespace(is_subscribed=True))),
        )
        # Отдельный пользователь в подтверждённой транзакции — его видят и другие соединения.
        async with factory() as setup:
            await add_site_user(setup, 99009901, "limit_race_user")
            user = (await setup.execute(sa.select(User).where(User.login_name == "limit_race_user"))).scalar_one()
            setup.add_all(
                StarImage(user_id=user.id, created_at=datetime(2026, 1, 1, 0, index))
                for index in range(MAX_IMAGES_PER_USER - 1)
            )
            await setup.commit()

        # Первая загрузка замирает сразу после FOR UPDATE — на подсчёте под блокировкой (второй
        # вызов _stored_count; первый — предпроверка), держа строку и не коммитя.
        first_locked, release_first = asyncio.Event(), asyncio.Event()
        counts = 0
        real_count = StarImageService._stored_count

        async def pausing_count(session: AsyncSession, user_id: int) -> int:
            nonlocal counts
            count = await real_count(session, user_id)
            counts += 1
            if counts == 2:
                first_locked.set()
                await release_first.wait()
            return count

        monkeypatch.setattr(service, "_stored_count", pausing_count)
        first = asyncio.create_task(service.save(user, png((16, 16))))
        second: asyncio.Task[UUID] | None = None
        try:
            await asyncio.wait_for(first_locked.wait(), timeout=5)
            second = asyncio.create_task(service.save(user, png((16, 16))))

            # Вторая загрузка упёрлась в блокировку строки: в pg_locks висит неудовлетворённый запрос.
            async def ungranted_locks() -> int:
                async with factory() as probe:
                    return (await probe.scalar(sa.text("SELECT count(*) FROM pg_locks WHERE NOT granted"))) or 0

            deadline = time.monotonic() + 5
            while await ungranted_locks() == 0:
                assert time.monotonic() < deadline, "вторая загрузка не дошла до блокировки строки"
                await asyncio.sleep(0.05)
            assert not second.done()

            release_first.set()
            first_id = await asyncio.wait_for(first, timeout=5)
            with pytest.raises(StarImageLimitReached):
                await asyncio.wait_for(second, timeout=5)

            async with factory() as check:
                stored = await check.scalar(
                    sa.select(sa.func.count()).select_from(StarImage).where(StarImage.user_id == user.id)
                )
            assert stored == MAX_IMAGES_PER_USER
            assert s3.put_object.await_count == 2
            s3.delete_object.assert_awaited_once()  # файл проигравшей; файл первой на месте
            assert s3.delete_object.await_args.args[0] != object_key(first_id)
        finally:
            release_first.set()
            for task in (first, second):
                if task is not None:
                    task.cancel()
            await asyncio.gather(*(task for task in (first, second) if task is not None), return_exceptions=True)
            async with factory() as cleanup:
                await cleanup.execute(sa.delete(User).where(User.id == user.id))
                await cleanup.commit()


class TestDelete:
    async def test_deletes_own_image_and_file(self, world):
        image_id = (await world.seed(2))[0]

        assert await world.service.delete(world.user.id, image_id) is True

        assert image_id not in await world.stored_ids()
        world.s3.delete_object.assert_awaited_once_with(object_key(image_id))

    async def test_foreign_image_is_untouched(self, world):
        other_id = await other_user_id(world.db, "other_streamer")
        foreign_id = (await world.seed(1, user_id=other_id))[0]

        assert await world.service.delete(world.user.id, foreign_id) is False

        assert await world.stored_ids(other_id) == [foreign_id]
        world.s3.delete_object.assert_not_awaited()

    async def test_missing_image(self, world):
        assert await world.service.delete(world.user.id, uuid4()) is False

    async def test_works_after_subscription_ended(self, world):
        """Убрать свои файлы можно и без подписки — гейта на удаление нет."""
        world.flags.return_value = SimpleNamespace(is_subscribed=False)
        image_id = (await world.seed(1))[0]

        assert await world.service.delete(world.user.id, image_id) is True


class TestResolve:
    async def test_own_image_for_subscribed_owner(self, world):
        image_id = (await world.seed(1))[0]

        assert await world.service.resolve(int(world.user.twitch_id), image_id) == image_id

    async def test_falls_back_when_subscription_ended(self, world):
        world.flags.return_value = SimpleNamespace(is_subscribed=False)
        image_id = (await world.seed(1))[0]

        assert await world.service.resolve(int(world.user.twitch_id), image_id) is None

    async def test_other_channel_cannot_use_image(self, world):
        image_id = (await world.seed(1))[0]

        assert await world.service.resolve(999999, image_id) is None
        world.flags.assert_not_awaited()

    async def test_unknown_image(self, world):
        assert await world.service.resolve(int(world.user.twitch_id), uuid4()) is None


class TestRead:
    async def test_returns_file_for_subscribed_owner(self, world):
        image_id = (await world.seed(1))[0]

        assert await world.service.read(image_id) == b"webp-bytes"
        world.s3.get_object.assert_awaited_once_with(object_key(image_id))

    async def test_denied_when_subscription_ended(self, world):
        world.flags.return_value = SimpleNamespace(is_subscribed=False)
        image_id = (await world.seed(1))[0]

        assert await world.service.read(image_id) is None
        world.s3.get_object.assert_not_awaited()

    async def test_missing_file_in_s3(self, world):
        world.s3.get_object.side_effect = FileNotExistError
        image_id = (await world.seed(1))[0]

        assert await world.service.read(image_id) is None

    async def test_unknown_image(self, world):
        assert await world.service.read(uuid4()) is None
        world.s3.get_object.assert_not_awaited()


class TestList:
    async def test_lists_only_own_images_in_upload_order(self, world):
        first, second = await world.seed(2)
        other_id = await other_user_id(world.db, "other_streamer")
        foreign_id = (await world.seed(1, user_id=other_id))[0]

        assert await world.service.list_ids(world.user.id) == [first, second]
        assert await world.service.list_ids(other_id) == [foreign_id]


class TestGate:
    async def test_can_use_reads_subscribed_flag(self, db_session, test_user):
        """Гейт — реальный BoostyService: без строки реестра не бустер, с «Подписан» — бустер."""
        service = StarImageService(
            db_session_factory=session_factory(db_session),
            s3=SimpleNamespace(),
            boosty=BoostyService(db_session_factory=session_factory(db_session)),
        )

        assert await service.can_use(test_user.id) is False

        db_session.add(BoostySupporter(user_id=test_user.id, is_subscribed=True, water_bundle=False))
        await db_session.flush()
        assert await service.can_use(test_user.id) is True
