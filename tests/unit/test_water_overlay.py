# ruff: noqa: S101, S105, S106, S107, ARG001, ARG002, ARG005, PT011, SLF001

"""Приватный оверлей «Вода»: роут /overlay/water (routers/web/overlays.py), список наград
GET /api/user/rewards с кэшем Redis (services/twitch_rewards.py) и server-side контекст
карточки на /panel/overlays (routers/web/pages.py:_water_context)."""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import pytest
from twitchAPI.type import TwitchAPIException

import utils.water_overlay
from routers.api.user.rewards import list_rewards
from routers.web import overlays as overlays_routes
from routers.web import pages as pages_routes
from services import twitch_rewards
from services.twitch_token_service import TwitchTokenExpiredError
from tests.unit.test_star_images_panel import panel_deps
from tests.unit.test_user_api import provide_overrides
from utils.overlay_secret import compute_legacy_overlay_secret, reset_overlay_secret
from utils.water_overlay import is_water_enabled

REWARD_ID = "11111111-1111-4111-8111-111111111111"
OTHER_REWARD = "22222222-2222-4222-8222-222222222222"
# test_user без overlay_secret: его секрет — legacy-значение (utils/overlay_secret.py).
SECRET = str(compute_legacy_overlay_secret("test_user"))
TEST_CHANNEL = 123456  # twitch_id фикстуры test_user (login test_user)
CACHE_KEY = f"twitch:rewards:{TEST_CHANNEL}"


class RewardsCache:
    """Строки с записью вызовов: TTL и содержимое кэша — часть контракта."""

    def __init__(self, values: dict[str, str] | None = None) -> None:
        self.values = dict(values or {})
        self.set_calls: list[tuple[str, int]] = []

    async def get_str(self, name: str, no_error: bool = True) -> str | None:
        return self.values.get(name)

    async def set_str(self, name: str, value: str, ttl: int = 3600, no_error: bool = True) -> None:
        self.values[name] = value
        self.set_calls.append((name, ttl))


def helix_rewards(*ids: str) -> list[SimpleNamespace]:
    return [
        SimpleNamespace(id=r_id, title=f"Награда {i}", cost=1000 * (i + 1), is_enabled=i != 1)
        for i, r_id in enumerate(ids)
    ]


def fake_twitch(rewards: list | None = None, error: Exception | None = None) -> SimpleNamespace:
    return SimpleNamespace(list_rewards=AsyncMock(return_value=list(rewards or []), side_effect=error))


def water_url(**overrides: str) -> str:
    params = {
        "channel_id": str(TEST_CHANNEL),
        "reward_id": REWARD_ID,
        "secret": SECRET,
        "color": "#1a94cc",
        "x": "0.25",
        "y": "0",
        **overrides,
    }
    return "/overlay/water?" + urlencode(params)


@pytest.fixture
def owner(monkeypatch, test_user):
    """Фикстурный test_user создан в БД и числится в списке каналов приватного оверлея."""
    monkeypatch.setattr(utils.water_overlay, "WATER_OVERLAY_LOGINS", frozenset({"test_user"}))
    return test_user


# ── Список каналов ──────────────────────────────────────────────────────────


def test_allowlist_is_case_insensitive_and_strict() -> None:
    assert is_water_enabled("quantum075")
    assert is_water_enabled("Quantum075")
    assert not is_water_enabled("some_streamer")
    assert not is_water_enabled("")
    assert not is_water_enabled(None)


# ── Роут /overlay/water ─────────────────────────────────────────────────────


async def test_overlay_hidden_for_channels_outside_allowlist(client, test_user) -> None:
    resp = await client.get(water_url())

    assert resp.status_code == 404


async def test_overlay_page_carries_link_parameters(client, owner) -> None:
    resp = await client.get(water_url())

    assert resp.status_code == 200
    html = resp.text
    assert "const CHANNEL_ID = 123456;" in html
    assert f"const REWARD_ID = {json.dumps(REWARD_ID)};" in html
    assert f"const OVERLAY_SECRET = {json.dumps(SECRET)};" in html
    assert 'const WATER_COLOR = "1a94cc";' in html
    assert "const WATER_X = 0.25;" in html
    assert "const WATER_Y = 0.0;" in html
    # SSE-канал reward с секретом из ссылки (шаблон собран на стороне клиента).
    assert "sse/${CHANNEL_ID}/reward?secret=${encodeURIComponent(OVERLAY_SECRET)}" in html
    assert 'src="/static/js/water.js"' in html
    assert "background: transparent" in html


async def test_overlay_page_defaults(client, owner) -> None:
    resp = await client.get(f"/overlay/water?channel_id={TEST_CHANNEL}&reward_id={REWARD_ID}&secret={SECRET}")

    html = resp.text
    assert "const WATER_X = 0.5;" in html
    assert "const WATER_Y = 0.0;" in html
    assert 'const WATER_COLOR = "1a94cc";' in html


@pytest.mark.parametrize(
    ("color", "expected"),
    [
        ("#1a94cc", "1a94cc"),
        ("#FF0000", "ff0000"),
        ("#ffffff", "ffffff"),  # pydantic сокращает до #fff — оверлей ждёт шесть цифр
        ("red", "ff0000"),
    ],
)
async def test_overlay_color_is_passed_as_full_hex(client, owner, color: str, expected: str) -> None:
    resp = await client.get(water_url(color=color))

    assert f'const WATER_COLOR = "{expected}";' in resp.text


async def test_overlay_allowlist_login_match_is_case_insensitive(client, monkeypatch, test_user) -> None:
    monkeypatch.setattr(utils.water_overlay, "WATER_OVERLAY_LOGINS", frozenset({"TEST_USER"}))

    resp = await client.get(water_url())

    assert resp.status_code == 200


async def test_overlay_unknown_channel_is_404(client, owner) -> None:
    resp = await client.get(water_url(channel_id="777777"))

    assert resp.status_code == 404


@pytest.mark.parametrize("wrong_secret", [str(uuid.uuid4()), str(uuid.UUID(int=0))])
async def test_overlay_rejects_wrong_secret(client, owner, wrong_secret: str) -> None:
    """Чужой секрет виден сразу (403), а не молча рвёт SSE-подключение уже в OBS:
    страница отдаётся только с секретом владельца канала."""
    resp = await client.get(water_url(secret=wrong_secret))

    assert resp.status_code == 403


async def test_overlay_follows_secret_reset(client, owner, test_user, db_session) -> None:
    """Сброс секрета в панели: старая ссылка больше не открывается, новая — работает."""
    assert (await client.get(water_url())).status_code == 200

    new_secret = await reset_overlay_secret(db_session, test_user)

    assert (await client.get(water_url())).status_code == 403
    assert (await client.get(water_url(secret=str(new_secret)))).status_code == 200


@pytest.mark.parametrize(
    "overrides",
    [
        {"reward_id": "not-a-uuid"},
        {"secret": ""},
        {"x": "1.5"},
        {"y": "-0.1"},
    ],
)
async def test_overlay_rejects_invalid_parameters(client, owner, overrides) -> None:
    resp = await client.get(water_url(**overrides))

    assert resp.status_code == 422


async def test_overlay_requires_reward_and_secret(client, owner) -> None:
    resp = await client.get(f"/overlay/water?channel_id={TEST_CHANNEL}")

    assert resp.status_code == 422


# ── Кэш наград: services/twitch_rewards.py ──────────────────────────────────


async def test_cold_cache_fetches_twitch_and_caches_for_ten_minutes() -> None:
    cache = RewardsCache()
    twitch = fake_twitch(helix_rewards("aaaa", "bbbb"))
    user = SimpleNamespace(twitch_id=str(TEST_CHANNEL))

    rewards = await twitch_rewards.get_channel_rewards(cache, twitch, user)

    assert rewards == [
        {"id": "aaaa", "title": "Награда 0", "cost": 1000, "is_enabled": True},
        {"id": "bbbb", "title": "Награда 1", "cost": 2000, "is_enabled": False},
    ]
    twitch.list_rewards.assert_awaited_once_with(user)
    assert cache.set_calls == [(CACHE_KEY, 10 * 60)]
    assert json.loads(cache.values[CACHE_KEY]) == rewards


async def test_warm_cache_skips_twitch() -> None:
    cached = [{"id": "aaaa", "title": "Из кэша", "cost": 5, "is_enabled": True}]
    cache = RewardsCache({CACHE_KEY: json.dumps(cached)})
    twitch = fake_twitch(helix_rewards("bbbb"))

    rewards = await twitch_rewards.get_channel_rewards(cache, twitch, SimpleNamespace(twitch_id=str(TEST_CHANNEL)))

    assert rewards == cached
    twitch.list_rewards.assert_not_awaited()


async def test_force_refresh_bypasses_cache_and_overwrites_it() -> None:
    cache = RewardsCache({CACHE_KEY: json.dumps([{"id": "old"}])})
    twitch = fake_twitch(helix_rewards("new"))
    user = SimpleNamespace(twitch_id=str(TEST_CHANNEL))

    rewards = await twitch_rewards.get_channel_rewards(cache, twitch, user, force_refresh=True)

    assert [r["id"] for r in rewards] == ["new"]
    twitch.list_rewards.assert_awaited_once_with(user)
    assert json.loads(cache.values[CACHE_KEY]) == rewards


@pytest.mark.parametrize("garbage", ["{not json", '"a string"', "42"])
async def test_corrupted_cache_is_refetched(garbage: str) -> None:
    cache = RewardsCache({CACHE_KEY: garbage})
    twitch = fake_twitch(helix_rewards("fresh"))

    rewards = await twitch_rewards.get_channel_rewards(cache, twitch, SimpleNamespace(twitch_id=str(TEST_CHANNEL)))

    assert [r["id"] for r in rewards] == ["fresh"]
    assert await twitch_rewards.read_cached_rewards(cache, str(TEST_CHANNEL)) == rewards


async def test_read_cached_rewards_never_calls_twitch() -> None:
    """Server-side рендер панели: только чтение кэша, холодный кэш — None (Твитч не спрашиваем)."""
    cache = RewardsCache({CACHE_KEY: json.dumps([{"id": "aaaa"}])})

    assert await twitch_rewards.read_cached_rewards(cache, str(TEST_CHANNEL)) == [{"id": "aaaa"}]
    assert await twitch_rewards.read_cached_rewards(cache, "999") is None


async def test_twitch_errors_propagate_to_the_endpoint() -> None:
    cache = RewardsCache()
    twitch = fake_twitch(error=TwitchAPIException("helix down"))

    with pytest.raises(TwitchAPIException):
        await twitch_rewards.get_channel_rewards(cache, twitch, SimpleNamespace(twitch_id=str(TEST_CHANNEL)))
    assert cache.values == {}


# ── Ручка GET /api/user/rewards ─────────────────────────────────────────────


def rewards_overrides(cache: RewardsCache, twitch) -> dict:
    return provide_overrides(list_rewards, {"cache": cache, "twitch": twitch})


async def test_endpoint_returns_rewards_and_fills_cache(client, user_auth_mock) -> None:
    cache = RewardsCache()
    twitch = fake_twitch(helix_rewards("aaaa", "bbbb"))

    with rewards_overrides(cache, twitch):
        resp = await client.get("/api/user/rewards")

    assert resp.status_code == 200
    assert [r["id"] for r in resp.json()] == ["aaaa", "bbbb"]
    assert twitch.list_rewards.await_count == 1
    assert cache.set_calls == [(CACHE_KEY, 10 * 60)]

    # Второй запрос — из кэша, Twitch не спрашивается.
    with rewards_overrides(cache, twitch):
        again = await client.get("/api/user/rewards")
    assert again.json() == resp.json()
    assert twitch.list_rewards.await_count == 1


async def test_endpoint_force_refresh_ignores_cache(client, user_auth_mock) -> None:
    cache = RewardsCache({CACHE_KEY: json.dumps([{"id": "old"}])})
    twitch = fake_twitch(helix_rewards("new"))

    with rewards_overrides(cache, twitch):
        resp = await client.get("/api/user/rewards", params={"force_refresh": 1})

    assert [r["id"] for r in resp.json()] == ["new"]
    twitch.list_rewards.assert_awaited_once()
    assert json.loads(cache.values[CACHE_KEY]) == [
        {"id": "new", "title": "Награда 0", "cost": 1000, "is_enabled": True}
    ]


async def test_endpoint_expired_token_asks_to_relogin(client, user_auth_mock) -> None:
    twitch = fake_twitch(error=TwitchTokenExpiredError("expired"))

    with rewards_overrides(RewardsCache(), twitch):
        resp = await client.get("/api/user/rewards")

    assert resp.status_code == 400
    assert "Токен Twitch недействителен" in resp.json()["message"]


async def test_endpoint_twitch_failure_is_400(client, user_auth_mock) -> None:
    twitch = fake_twitch(error=TwitchAPIException("helix down"))

    with rewards_overrides(RewardsCache(), twitch):
        resp = await client.get("/api/user/rewards")

    assert resp.status_code == 400
    assert resp.json()["message"] == "helix down"


async def test_endpoint_requires_auth(client) -> None:
    resp = await client.get("/api/user/rewards")

    assert resp.status_code == 401


# ── Карточка на /panel/overlays: pages._water_context ───────────────────────


def panel_user(
    login: str = "test_user",
    *,
    tts: SimpleNamespace | None = None,
    memealerts_reward: str | None = None,
    sticker_reward: str | None = None,
) -> SimpleNamespace:
    """Мок User с наградами фич бота (tts=None — «TTS не настроен», иначе tts_reward_id)."""
    return SimpleNamespace(
        twitch_id=str(TEST_CHANNEL),
        login_name=login,
        settings=SimpleNamespace(ai_sticker_reward_id=sticker_reward),
        memealerts=SimpleNamespace(memealerts_reward=memealerts_reward),
        tts=tts,
    )


async def test_water_context_hidden_for_other_users(monkeypatch) -> None:
    cache = RewardsCache({CACHE_KEY: json.dumps([{"id": "aaaa"}])})
    monkeypatch.setattr(utils.water_overlay, "WATER_OVERLAY_LOGINS", frozenset({"someone_else"}))

    context = await pages_routes._water_context(cache, panel_user())

    assert context == {"water_rewards": [], "water_occupied": {}}


async def test_water_context_reads_rewards_from_cache_and_marks_occupied(monkeypatch) -> None:
    cache = RewardsCache({CACHE_KEY: json.dumps([{"id": "aaaa"}, {"id": "bbbb"}, {"id": "cccc"}])})
    monkeypatch.setattr(utils.water_overlay, "WATER_OVERLAY_LOGINS", frozenset({"test_user"}))
    tts_reward, sticker_reward = uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"), "bbbb"
    user = panel_user(
        tts=SimpleNamespace(tts_reward_id=tts_reward),
        memealerts_reward="cccc",
        sticker_reward=sticker_reward,
    )

    context = await pages_routes._water_context(cache, user)

    assert context["water_rewards"] == [{"id": "aaaa"}, {"id": "bbbb"}, {"id": "cccc"}]
    assert context["water_occupied"] == {
        "cccc": "мемкоины",
        "bbbb": "ИИ-стикеры",
        str(tts_reward): "TTS",
    }


async def test_water_context_with_cold_cache_gives_empty_list(monkeypatch) -> None:
    """Холодный кэш — карточка без вариантов; список дотянет фронт (/api/user/rewards)."""
    monkeypatch.setattr(utils.water_overlay, "WATER_OVERLAY_LOGINS", frozenset({"test_user"}))

    context = await pages_routes._water_context(RewardsCache(), panel_user())

    assert context == {"water_rewards": [], "water_occupied": {}}


async def test_water_context_user_without_tts(monkeypatch) -> None:
    monkeypatch.setattr(utils.water_overlay, "WATER_OVERLAY_LOGINS", frozenset({"test_user"}))
    user = panel_user(tts=None, memealerts_reward="cccc")

    context = await pages_routes._water_context(RewardsCache(), user)

    assert context["water_occupied"] == {"cccc": "мемкоины"}


# ── Карточка на /panel/overlays: разметка ───────────────────────────────────


def panel_cache(cache: RewardsCache):
    """Provide[Container.cache] раздела панели — мок; boosty/star_images — фейки (tests/unit/test_star_images_panel.py):
    реальный контейнер ходил бы в настоящую БД и Redis."""
    return panel_deps(cache)


async def test_panel_overlays_hides_water_card_for_other_users(client, user_auth_mock, monkeypatch) -> None:
    monkeypatch.setattr(utils.water_overlay, "WATER_OVERLAY_LOGINS", frozenset({"someone_else"}))

    with panel_cache(RewardsCache()):
        resp = await client.get("/panel/overlays")

    assert resp.status_code == 200
    assert "overlay/water" not in resp.text
    assert "reward-select" not in resp.text


async def test_panel_overlays_renders_water_card_for_owner(client, user_auth_mock, monkeypatch) -> None:
    rewards = [
        {"id": REWARD_ID, "title": "Вылить воду", "cost": 5000, "is_enabled": True},
        {"id": OTHER_REWARD, "title": "Старая", "cost": 100, "is_enabled": False},
    ]
    monkeypatch.setattr(utils.water_overlay, "WATER_OVERLAY_LOGINS", frozenset({"test_user"}))

    with panel_cache(RewardsCache({CACHE_KEY: json.dumps(rewards)})):
        resp = await client.get("/panel/overlays")

    assert resp.status_code == 200
    html = resp.text
    assert 'data-base="http://test/overlay/water"' in html
    assert 'data-secret="always"' in html
    assert 'data-required-param="reward_id"' in html
    assert f'<option value="{REWARD_ID}"' in html
    assert "Вылить воду — 5000" in html
    assert "Старая — 100 (выключена)" in html
    assert "q0ui-point-picker" in html
    assert 'data-param-x="pos"' in html  # звёздочка: пикер вместо двух слайдеров
    # Награды фич бота (в моке не заданы) помечаются как занятые только если выбраны.
    assert "занята:" not in html


async def test_panel_overlays_marks_rewards_of_bot_features_as_occupied(client, user_auth_mock, monkeypatch) -> None:
    """Награды фич бота нельзя выбрать для оверлея: option disabled + подпись, кто занял."""
    rewards = [{"id": r, "title": r[:4], "cost": 1, "is_enabled": True} for r in (REWARD_ID, OTHER_REWARD)]
    monkeypatch.setattr(utils.water_overlay, "WATER_OVERLAY_LOGINS", frozenset({"test_user"}))
    user_auth_mock.settings.ai_sticker_reward_id = uuid.UUID(REWARD_ID)
    user_auth_mock.memealerts.memealerts_reward = uuid.UUID(OTHER_REWARD)

    with panel_cache(RewardsCache({CACHE_KEY: json.dumps(rewards)})):
        resp = await client.get("/panel/overlays")

    html = resp.text
    assert f'<option value="{REWARD_ID}" disabled>' in html
    assert "1111 — 1 (занята: ИИ-стикеры)" in html
    assert "2222 — 1 (занята: мемкоины)" in html


def test_water_route_registered_in_overlays_router() -> None:
    """Роут объявлен в overlays-роутере приложения (иначе ссылка из панели была бы 404)."""
    paths = {getattr(route, "path", "") for route in overlays_routes.router.routes}

    assert "/overlay/water" in paths
