# ruff: noqa: S101, ARG001, ARG002

"""API своих картинок оверлея «Звёздочка» (routers/api/user/overlay_images.py): загрузка и удаление —
авторизация сессией, маппинг ошибок сервиса в HTTP, рейт-лимит и размер файла до чтения тела."""

import io
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from PIL import Image

from routers.api.user.overlay_images import delete_star_image, upload_star_image
from services.overlay_images import MAX_UPLOAD_BYTES, StarImageForbidden, StarImageLimitReached, StarImageRejected
from tests.unit.test_user_api import provide_overrides

UPLOAD = "/api/user/overlay/star-images"


def webp(size=(32, 32)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", size, (255, 0, 0, 255)).save(buf, "WEBP")
    return buf.getvalue()


class World:
    def __init__(self, *, rate_limit_allows: bool = True) -> None:
        self.image_id = uuid4()
        self.service = SimpleNamespace(save=AsyncMock(return_value=self.image_id), delete=AsyncMock(return_value=True))
        self.cache = SimpleNamespace(check_rate_limit=AsyncMock(return_value=rate_limit_allows))

    def upload_installed(self):
        return provide_overrides(upload_star_image, {"star_images": self.service, "cache": self.cache})

    def delete_installed(self):
        return provide_overrides(delete_star_image, {"star_images": self.service})


def upload(client, data: bytes | None = None):
    return client.post(UPLOAD, files={"file": ("star.webp", webp() if data is None else data, "image/webp")})


class TestUpload:
    async def test_requires_session(self, client):
        resp = await upload(client)

        assert resp.status_code == 401

    async def test_returns_uuid_of_saved_image(self, client, user_auth_mock):
        world = World()
        data = webp()
        with world.upload_installed():
            resp = await upload(client, data)

        assert resp.status_code == 201
        assert resp.json() == {"id": str(world.image_id)}
        user_id, uploaded = world.service.save.await_args.args
        assert user_id is user_auth_mock
        assert uploaded == data

    @pytest.mark.parametrize(
        ("error", "status", "detail"),
        [
            (StarImageForbidden, 403, "Свои картинки доступны только подписчикам на Boosty."),
            (StarImageLimitReached, 409, "Хранится не больше 10 картинок — сначала удалите лишнюю."),
            (StarImageRejected("битый файл"), 415, "битый файл"),
        ],
    )
    async def test_service_errors_become_http_errors_with_message(self, client, user_auth_mock, error, status, detail):
        world = World()
        world.service.save.side_effect = error
        with world.upload_installed():
            resp = await upload(client)

        assert resp.status_code == status
        assert resp.json() == {"detail": detail}

    async def test_rate_limit_is_checked_first(self, client, user_auth_mock):
        world = World(rate_limit_allows=False)
        with world.upload_installed():
            resp = await upload(client, b"not an image")

        assert resp.status_code == 429
        world.service.save.assert_not_awaited()
        # enforce_rate_limit вызывает check_rate_limit позиционно: ключ, лимит, окно.
        world.cache.check_rate_limit.assert_awaited_once_with(f"star_image_upload:{user_auth_mock.id}", 5, 600)

    async def test_oversized_file_is_refused_before_reading_body(self, client, user_auth_mock):
        world = World()
        with world.upload_installed():
            resp = await upload(client, b"x" * (MAX_UPLOAD_BYTES + 1))

        assert resp.status_code == 413
        assert "5 МБ" in resp.json()["detail"]
        world.service.save.assert_not_awaited()

    async def test_file_field_is_required(self, client, user_auth_mock):
        world = World()
        with world.upload_installed():
            resp = await client.post(UPLOAD, data={"name": "no file"})

        assert resp.status_code == 422
        world.service.save.assert_not_awaited()


class TestDelete:
    async def test_requires_session(self, client):
        resp = await client.delete(f"{UPLOAD}/{uuid4()}")

        assert resp.status_code == 401

    async def test_deletes_own_image(self, client, user_auth_mock):
        world = World()
        with world.delete_installed():
            resp = await client.delete(f"{UPLOAD}/{world.image_id}")

        assert resp.status_code == 200
        assert resp.json() == {"result": True}
        world.service.delete.assert_awaited_once_with(user_auth_mock.id, world.image_id)

    async def test_missing_or_foreign_image_is_404(self, client, user_auth_mock):
        world = World()
        world.service.delete.return_value = False
        with world.delete_installed():
            resp = await client.delete(f"{UPLOAD}/{world.image_id}")

        assert resp.status_code == 404
        assert resp.json() == {"detail": "Image not found"}

    async def test_invalid_uuid_is_422(self, client, user_auth_mock):
        world = World()
        with world.delete_installed():
            resp = await client.delete(f"{UPLOAD}/not-a-uuid")

        assert resp.status_code == 422
        world.service.delete.assert_not_awaited()
