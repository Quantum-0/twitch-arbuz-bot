# ruff: noqa: S101, ARG001, ARG002

"""Страницы оверлеев OBS (routers/web/overlays.py), не закрытые отдельными файлами тестов:
открываются без сессии, отмечают использование оверлеев каналом, параметры уходят в шаблон."""

import re
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest

import routers.web.overlays as overlays
from routers.web.overlays import overlay_tts_speech
from services.tts import TTSServiceError
from tests.unit.test_user_api import provide_overrides
from utils.overlay_secret import compute_legacy_overlay_secret

CHANNEL_ID = 123456
CHANNEL = "test_user"
CHANNEL_PARAM = {"channel_id": CHANNEL_ID}

# Страницы, которым кроме канала ничего не нужно: путь → метка в шаблоне.
# Виджет «Музыки» не привязан к каналу — channel_id в его шаблон не пишется.
SIMPLE_PAGES = (
    ("/overlay/star", str(CHANNEL_ID)),
    ("/overlay/xp-error", str(CHANNEL_ID)),
    ("/overlay/fireworks", str(CHANNEL_ID)),
    ("/overlay/start-wait", str(CHANNEL_ID)),
    ("/overlay/ya-music-widget", "EvT (Pulsma)"),
    ("/overlay/halloween", str(CHANNEL_ID)),
    ("/overlay/pair", str(CHANNEL_ID)),
)
SIMPLE_PATHS = [path for path, _ in SIMPLE_PAGES]


@pytest.fixture(autouse=True)
def overlay_usage(monkeypatch) -> AsyncMock:
    """Отметка использования оверлеев пишет в БД через контейнер — здесь заменена."""
    touch = AsyncMock()
    monkeypatch.setattr(overlays, "touch_overlay_usage", touch)
    return touch


@pytest.fixture(autouse=True)
def star_images():
    """Свои картинки «Звёздочки»: сервис подменён (непереопределённая Provide-зависимость собрала бы
    реальный контейнер). По умолчанию своя картинка не находится — страница рисует звёздочку."""
    fake = SimpleNamespace(resolve=AsyncMock(return_value=None))
    with provide_overrides(overlays.overlay_star, {"star_images": fake}):
        yield fake


@pytest.mark.parametrize(("path", "marker"), SIMPLE_PAGES)
async def test_page_opens_without_session_and_marks_overlay_usage(client, overlay_usage, test_user, path, marker):
    """Ссылку оверлея OBS открывает браузер без сессии сайта; обращение отмечает канал как использующий оверлеи."""
    resp = await client.get(path, params=CHANNEL_PARAM)

    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    assert marker in resp.text
    overlay_usage.assert_awaited_once_with(channel_id=CHANNEL_ID)


@pytest.mark.parametrize("path", SIMPLE_PATHS)
async def test_channel_id_is_required(client, overlay_usage, path):
    resp = await client.get(path)

    assert resp.status_code == 422
    overlay_usage.assert_not_awaited()


@pytest.mark.parametrize(
    ("path", "params"),
    [
        ("/overlay/fireworks", {"particle_count": 9}),
        ("/overlay/fireworks", {"particle_count": 301}),
        ("/overlay/fireworks", {"gravity": 0.5}),
        ("/overlay/xp-error", {"scale": 0.2}),
        ("/overlay/ya-music-widget", {"widget-type": "unknown"}),
        ("/overlay/pair", {"grid": "9x9"}),
        ("/overlay/pair", {"restart_delay": 2}),
        ("/overlay/pair", {"theme": "neon"}),
    ],
)
async def test_parameters_outside_allowed_range_are_422(client, path, params):
    resp = await client.get(path, params={**CHANNEL_PARAM, **params})

    assert resp.status_code == 422


async def test_jumping_chibi_uses_timer_in_milliseconds(client, overlay_usage):
    default = await client.get("/overlay/jumping-chibi")
    custom = await client.get("/overlay/jumping-chibi", params={"timer": 5})

    assert default.status_code == 200
    assert "180000" in default.text  # 3 минуты по умолчанию
    assert custom.status_code == 200
    assert "5000" in custom.text
    overlay_usage.assert_not_awaited()  # виджет не привязан к каналу


async def test_ya_music_widget_variants(client):
    for widget_type in ("pulsma", "battlebeats"):
        resp = await client.get("/overlay/ya-music-widget", params={**CHANNEL_PARAM, "widget-type": widget_type})

        assert resp.status_code == 200


async def test_tts_overlay_points_to_speech_endpoint(client, overlay_usage, test_user):
    from config import settings

    resp = await client.get("/overlay/tts", params=CHANNEL_PARAM)

    assert resp.status_code == 200
    assert "http://test/overlay/tts/speech" in resp.text
    assert settings.tts.model in resp.text  # у канала нет своих настроек — модель по умолчанию
    overlay_usage.assert_awaited_once_with(channel_id=CHANNEL_ID)


class TestTTSSpeech:
    def _tts(self, audio=b"MP3", content_type="audio/mpeg"):
        return SimpleNamespace(synthesize=AsyncMock(return_value=(audio, content_type)))

    async def test_empty_input_is_400(self, client):
        tts = self._tts()

        with provide_overrides(overlay_tts_speech, {"tts_service": tts}):
            resp = await client.post("/overlay/tts/speech", json={"input": "   "})

        assert resp.status_code == 400
        assert resp.json()["detail"] == "Empty input"
        tts.synthesize.assert_not_awaited()

    async def test_input_is_required(self, client):
        with provide_overrides(overlay_tts_speech, {"tts_service": self._tts()}):
            resp = await client.post("/overlay/tts/speech", json={})

        assert resp.status_code == 422

    @pytest.mark.parametrize(
        ("message", "expected_status"),
        [("TTS is not configured", 503), ("aitunnel: upstream timeout", 502)],
    )
    async def test_synthesis_failure_is_503_or_502(self, client, message, expected_status):
        tts = self._tts()
        tts.synthesize.side_effect = TTSServiceError(message)

        with provide_overrides(overlay_tts_speech, {"tts_service": tts}):
            resp = await client.post("/overlay/tts/speech", json={"input": "привет"})

        assert resp.status_code == expected_status
        assert resp.json() == {"detail": message}

    @pytest.mark.parametrize("model", [None, "tts-1-hd"])
    async def test_audio_is_returned(self, client, model):
        tts = self._tts()

        with provide_overrides(overlay_tts_speech, {"tts_service": tts}):
            resp = await client.post("/overlay/tts/speech", json={"input": "  привет  ", "model": model})

        assert resp.status_code == 200
        assert resp.content == b"MP3"
        assert resp.headers["content-type"] == "audio/mpeg"
        tts.synthesize.assert_awaited_once_with("привет", model=model)


class TestSlovotronRedirect:
    @pytest.mark.parametrize("channel", [CHANNEL, "ghost"])
    async def test_redirects_to_game_with_channel_secret(self, client, overlay_usage, test_user, channel):
        """Оверлей — редирект на игру Словотрона с секретом канала в ссылке: вебхуки игры подписаны им же.
        Незнакомый канал тоже получает ссылку (секрет считается по имени) — сам вебхук потом отвергается (404)."""
        resp = await client.get(
            "/overlay/slovotron", params={"channel_name": channel, "inactive_timeout": 7, "inactive_opacity": 0.6}
        )

        assert resp.status_code == 307
        url = urlsplit(resp.headers["location"])
        assert f"{url.scheme}://{url.netloc}" == "https://slovotron.fra3a.ru"
        query = {key: values[0] for key, values in parse_qs(url.query).items()}
        assert query == {
            "obs-overlay": "1",
            "transparent_background": "1",
            "channel": channel,
            "inactive_timeout": "7",
            "inactive_opacity": "0.6",
            "webhook_secret": str(compute_legacy_overlay_secret(channel)),
            "win_notification_enable": "0",
            "webhook_url": "http://test/api/webhook/slovotron",
        }
        overlay_usage.assert_awaited_once_with(channel_name=channel)


class TestStarFigure:
    """Параметр ``image`` ссылки «Звёздочки»: встроенная фигура или uuid своей картинки владельца
    (docs/overlays.md) — после проверок владельца и флага «Подписан»."""

    @staticmethod
    def rendered_image(html: str) -> str:
        match = re.search(r'const IMAGE = "([^"]*)";', html)
        assert match is not None
        return match.group(1)

    async def test_default_is_star(self, client):
        resp = await client.get("/overlay/star", params=CHANNEL_PARAM)

        assert resp.status_code == 200
        assert self.rendered_image(resp.text) == "star"

    @pytest.mark.parametrize("figure", ["star", "ball", "heart"])
    async def test_builtin_figure(self, client, figure):
        resp = await client.get("/overlay/star", params={**CHANNEL_PARAM, "image": figure})

        assert resp.status_code == 200
        assert self.rendered_image(resp.text) == figure

    @pytest.mark.parametrize("value", ["ballon", "123", "star ", ""])
    async def test_not_a_figure_nor_uuid_is_422(self, client, value):
        resp = await client.get("/overlay/star", params={**CHANNEL_PARAM, "image": value})

        assert resp.status_code == 422

    async def test_own_image_of_subscribed_owner(self, client, star_images):
        image_id = uuid4()
        star_images.resolve.return_value = image_id

        resp = await client.get("/overlay/star", params={**CHANNEL_PARAM, "image": str(image_id)})

        assert self.rendered_image(resp.text) == str(image_id)
        star_images.resolve.assert_awaited_once_with(CHANNEL_ID, image_id)

    async def test_denied_image_falls_back_to_star(self, client, star_images):
        """Чужая, удалённая картинка или владелец без «Подписан» — страница открывается со звёздочкой,
        а не ошибкой: OBS показал бы заглушку. Фигуру из ссылки при этом не подставляем."""
        resp = await client.get("/overlay/star", params={**CHANNEL_PARAM, "image": str(uuid4())})

        assert resp.status_code == 200
        assert self.rendered_image(resp.text) == "star"

    async def test_uuid_without_dashes_is_normalised(self, client, star_images):
        image_id = uuid4()
        star_images.resolve.return_value = image_id

        resp = await client.get("/overlay/star", params={**CHANNEL_PARAM, "image": image_id.hex})

        assert self.rendered_image(resp.text) == str(image_id)

    async def test_other_parameters_are_untouched(self, client):
        resp = await client.get("/overlay/star", params={**CHANNEL_PARAM, "image": "ball", "size": 64})

        assert "const SIZE = 64;" in resp.text


class TestPairDeck:
    @pytest.mark.parametrize(("grid", "spiral"), [("2x5", False), ("3x3", True)])
    async def test_deck_keeps_channel_owner_and_reports_spiral_card(
        self, client, overlay_usage, test_user, grid, spiral
    ):
        """Свежая колода для перезапуска игры: в базе только владелец канала — он и составляет колоду."""
        resp = await client.get("/overlay/pair/deck", params={"channel_id": CHANNEL_ID, "grid": grid})

        assert resp.status_code == 200
        assert resp.json() == {
            "cards": [{"id": CHANNEL, "img": test_user.profile_image_url, "caption": CHANNEL}],
            "spiral": spiral,
        }
        overlay_usage.assert_awaited_once_with(channel_id=CHANNEL_ID)
