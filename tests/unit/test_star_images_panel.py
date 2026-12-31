# ruff: noqa: S101, ARG001, ARG002

"""Карточка «Звёздочка» на /panel/overlays: плитки фигур — всем, галерея своих картинок — по флагу
«Подписан» (routers/web/pages.py:_star_images_context, docs/overlays.md)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

from config import settings
from database.models import BoostySupporter, StarImage
from routers.web import pages as pages_routes
from services.boosty import BoostyService
from services.overlay_images import MAX_IMAGES_PER_USER, StarImageService
from tests.unit.fixtures.fake_redis import session_factory
from tests.unit.test_user_api import provide_overrides

IMAGE_IDS = [UUID(f"aaaaaaaa-0000-4000-8000-{index:012d}") for index in (1, 2)]


def panel_deps(cache=None, *, subscribed: bool = False, image_ids=()):
    """Provide-зависимости раздела панели: без подмены реальный контейнер ходил бы в настоящую БД и Redis.
    ``boosty``/``star_images`` — то, что карточка «Звёздочки» читает при рендере в /panel/overlays;
    ``is_subscribed`` — та же проверка подписки для раздела клипов в /panel/telegram (docs/clips.md)."""
    return provide_overrides(
        pages_routes.control_panel_section,
        {
            "cache": cache,
            "boosty": SimpleNamespace(
                flags=AsyncMock(return_value=SimpleNamespace(is_subscribed=subscribed)),
                is_subscribed=AsyncMock(return_value=subscribed),
            ),
            "star_images": SimpleNamespace(list_ids=AsyncMock(return_value=list(image_ids))),
        },
    )


async def get_overlays_page(client, **deps):
    with panel_deps(**deps):
        return await client.get("/panel/overlays")


class TestFigureTiles:
    async def test_everyone_gets_three_figures_with_star_selected(self, client, user_auth_mock):
        resp = await get_overlays_page(client)

        assert resp.status_code == 200
        assert 'data-param="image" name="star-figure" value="star" checked' in resp.text
        assert 'data-param="image" name="star-figure" value="ball"' in resp.text
        assert 'data-param="image" name="star-figure" value="heart"' in resp.text
        assert "Звёздочка" in resp.text
        assert "Шарик" in resp.text
        assert "Сердечко" in resp.text


class TestGallery:
    async def test_hidden_for_non_boosters_with_boosty_link(self, client, user_auth_mock):
        resp = await get_overlays_page(client)

        assert resp.status_code == 200
        assert 'class="star-gallery"' not in resp.text
        assert f'href="{settings.boosty.subscribe_url}"' in resp.text
        assert "подписчиков на Boosty" in resp.text

    async def test_boosters_get_collapsed_gallery_with_upload(self, client, user_auth_mock):
        resp = await get_overlays_page(client, subscribed=True, image_ids=IMAGE_IDS)

        assert resp.status_code == 200
        html = resp.text
        assert 'class="star-gallery-toggle" type="button" aria-expanded="false"' in html
        assert '<div class="star-gallery-body" hidden>' in html  # свёрнута
        assert f'<span class="star-gallery-count">2 / {MAX_IMAGES_PER_USER}</span>' in html
        assert "star-gallery-upload" in html
        assert 'accept="image/png,image/jpeg,image/webp,image/gif"' in html
        for image_id in IMAGE_IDS:
            assert f'value="{image_id}"' in html  # radio выбора — общий параметр ссылки
            assert f'src="/files/star-images/{image_id}"' in html
        assert html.count('class="star-gallery-delete"') == 2
        assert "до 5 МБ" in html
        # Плитки галереи и фигуры — одна radio-группа: выбрать можно что-то одно.
        assert html.count('name="star-figure"') == 3 + len(IMAGE_IDS)

    async def test_booster_without_images_gets_empty_gallery(self, client, user_auth_mock):
        resp = await get_overlays_page(client, subscribed=True)

        assert resp.status_code == 200
        assert "star-gallery-upload" in resp.text
        assert f'<span class="star-gallery-count">0 / {MAX_IMAGES_PER_USER}</span>' in resp.text

    async def test_after_subscription_ended_images_are_manageable_only(self, client, user_auth_mock):
        """Без «Подписан» свои картинки не выбрать и не загрузить, но удалить — можно."""
        resp = await get_overlays_page(client, subscribed=False, image_ids=IMAGE_IDS)

        assert resp.status_code == 200
        html = resp.text
        assert "star-gallery" in html
        assert "Подписка Boosty закончилась" in html
        assert "star-gallery-upload" not in html
        assert html.count('class="star-gallery-tile unavailable"') == 2
        for image_id in IMAGE_IDS:
            assert f'value="{image_id}"' not in html  # выбрать нельзя — в ссылке не окажется
        assert html.count('class="star-gallery-delete"') == 2


class TestContext:
    async def test_context_reads_flag_and_images_from_services(self, db_session, test_user):
        boosty = BoostyService(db_session_factory=session_factory(db_session))
        star_images = StarImageService(
            db_session_factory=session_factory(db_session),
            s3=SimpleNamespace(),
            boosty=boosty,
        )
        db_session.add(StarImage(id=IMAGE_IDS[0], user_id=test_user.id))
        await db_session.flush()

        context = await pages_routes._star_images_context(boosty, star_images, test_user)

        assert context == {"star_images_enabled": False, "star_images": IMAGE_IDS[:1], "star_images_limit": 10}

        db_session.add(BoostySupporter(user_id=test_user.id, is_subscribed=True))
        await db_session.flush()

        context = await pages_routes._star_images_context(boosty, star_images, test_user)

        assert context["star_images_enabled"] is True
