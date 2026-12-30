# ruff: noqa: S101, ARG001, ARG002

"""Отдача файлов (routers/web/file_storage.py): сгенерированные стикеры, референсы и свои картинки
оверлея «Звёздочка» — содержимое, тип, заголовки кэширования, 404. Публично: файлы читают страницы
профилей, панель и оверлеи в OBS."""

from collections.abc import Generator
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from routers.web.file_storage import get_file
from services.s3 import FileNotExistError
from tests.unit.test_user_api import provide_overrides

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 16
WEBP = b"RIFF" + b"0" * 16
STICKER_ID = UUID("11111111-1111-4111-8111-111111111111")
REFERENCE_ID = UUID("22222222-2222-4222-8222-222222222222")
STAR_IMAGE_ID = UUID("55555555-5555-4555-8555-555555555555")
STICKER = f"/files/ai-gen-stickers/{STICKER_ID}"
REFERENCE = f"/files/refs/{REFERENCE_ID}"
STAR_IMAGE = f"/files/star-images/{STAR_IMAGE_ID}"


class World:
    def __init__(
        self,
        *,
        sticker: bytes | None = None,
        reference: bytes | None = None,
        star_image: bytes | None = None,
    ) -> None:
        self.stickers = SimpleNamespace(get_sticker=AsyncMock(return_value=sticker))
        self.s3 = SimpleNamespace(get_object=AsyncMock(return_value=reference))
        # Гейт «Подписан» и наличие файла — внутри сервиса; роуту достаточно «нет файла».
        self.star_images = SimpleNamespace(read=AsyncMock(return_value=star_image))
        if reference is None:
            self.s3.get_object.side_effect = FileNotExistError

    @contextmanager
    def installed(self) -> Generator["World", None, None]:
        with provide_overrides(get_file, {"stickers": self.stickers, "s3": self.s3, "star_images": self.star_images}):
            yield self


class TestSticker:
    async def test_content_is_served_without_caching(self, client):
        with World(sticker=PNG).installed():
            resp = await client.get(STICKER)

        assert resp.status_code == 200
        assert resp.content == PNG
        assert resp.headers["content-type"] == "image/png"
        # Стикер по одному file_id может перевыпускаться — браузер не держит его в кэше.
        assert resp.headers["cache-control"] == "no-cache, no-store, must-revalidate"
        assert resp.headers["pragma"] == "no-cache"
        assert resp.headers["expires"] == "0"

    @pytest.mark.parametrize(
        ("params", "mark_viewed"), [({}, False), ({"mark_viewed": "false"}, False), ({"mark_viewed": "true"}, True)]
    )
    async def test_mark_viewed_flag_is_forwarded(self, client, params, mark_viewed):
        """Кто показал стикер в эфире, тот и отмечает его показанным — остальные показы это не трогают."""
        with World(sticker=PNG).installed() as world:
            resp = await client.get(STICKER, params=params)

        assert resp.status_code == 200
        world.stickers.get_sticker.assert_awaited_once_with(STICKER_ID, mark_viewed)

    async def test_missing_sticker_is_404(self, client):
        with World(sticker=None).installed() as world:
            resp = await client.get(STICKER)

        assert resp.status_code == 404
        world.s3.get_object.assert_not_awaited()


class TestReference:
    async def test_content_is_served(self, client):
        with World(reference=PNG).installed() as world:
            resp = await client.get(REFERENCE)

        assert resp.status_code == 200
        assert resp.content == PNG
        assert resp.headers["content-type"] == "image/png"
        assert "cache-control" not in resp.headers
        world.s3.get_object.assert_awaited_once_with(f"refs/{REFERENCE_ID}.png")
        world.stickers.get_sticker.assert_not_awaited()

    async def test_missing_reference_is_404(self, client):
        with World().installed():
            resp = await client.get(REFERENCE)

        assert resp.status_code == 404


class TestStarImage:
    """Своя картинка оверлея «Звёздочка»: сервис сам решает, отдавать ли файл (владелец «Подписан»)."""

    async def test_content_is_served_as_webp_with_day_long_cache(self, client):
        with World(star_image=WEBP).installed() as world:
            resp = await client.get(STAR_IMAGE)

        assert resp.status_code == 200
        assert resp.content == WEBP
        assert resp.headers["content-type"] == "image/webp"
        # uuid неизменяем: браузер держит файл сутки.
        assert resp.headers["cache-control"] == "public, max-age=86400"
        world.star_images.read.assert_awaited_once_with(STAR_IMAGE_ID)
        world.s3.get_object.assert_not_awaited()

    async def test_denied_or_missing_image_is_404(self, client):
        """Нет строки, выключен флаг или нет файла в S3 — одинаково 404, без раскрытия причины."""
        with World().installed():
            resp = await client.get(STAR_IMAGE)

        assert resp.status_code == 404


@pytest.mark.parametrize(
    "path",
    [
        f"/files/unknown-dir/{STICKER_ID}",
        "/files/ai-gen-stickers/not-a-uuid",
        "/files/refs/11111111-1111-4111-8111-11111111111x",
    ],
)
async def test_unknown_dir_or_malformed_id_is_422(client, path):
    resp = await client.get(path)

    assert resp.status_code == 422
