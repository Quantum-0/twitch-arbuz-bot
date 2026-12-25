# ruff: noqa: S101, S105, S106, S107, ARG001, ARG002, ARG005, PT011, SLF001

"""Юнит-тесты Twitch-клиента: app-token, отправка сообщений, EventSub-подписки,
награды (update/validate/fix_autofulfill) и модерация."""

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from twitchAPI.type import TwitchResourceNotFound, UnauthorizedException

import twitch.client.twitch as tw
from services import live_instrumentation as li
from services.twitch_token_service import TwitchTokenExpiredError
from tests.unit.fixtures.fake_redis import FakeRedis
from twitch.client.twitch import RewardProblem, SetChannelGameStatus, ShoutoutStatus, Twitch, TwitchApiError


class FakeResponse:
    def __init__(self, status_code: int = 200, body: dict[str, Any] | None = None):
        self.status_code = status_code
        self._body = body or {}
        self.text = str(body)

    @property
    def text(self) -> str:
        return self._text

    @text.setter
    def text(self, value: str) -> None:
        self._text = value

    @property
    def is_success(self) -> bool:
        return self.status_code < 400

    def json(self) -> dict[str, Any]:
        return self._body

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class HttpRouterFake:
    """Фейк httpx.AsyncClient: маршрутизация POST по URL."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.eventsub_response = FakeResponse(200, {"id": "sub-1"})
        self.chat_response = FakeResponse(200, {"message_id": "m1"})
        self.ext_response = FakeResponse(204)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args: Any) -> bool:
        return False

    async def post(self, url: str, **kwargs: Any) -> FakeResponse:
        self.requests.append({"url": url, **kwargs})
        if "oauth2/token" in url:
            return FakeResponse(200, {"access_token": "app-token", "expires_in": 3600})
        if "eventsub/subscriptions" in url:
            return self.eventsub_response
        if "chat/messages" in url:
            return self.chat_response
        if "extensions/chat" in url:
            return self.ext_response
        return FakeResponse(200)

    # для совместимости
    async def get(self, url: str, **kwargs: Any) -> FakeResponse:  # noqa: ARG002
        return FakeResponse(200)


def make_sub(sub_id: str, sub_type: str, condition: dict[str, str], status: str = "enabled") -> SimpleNamespace:
    return SimpleNamespace(id=sub_id, type=sub_type, condition=condition, status=status)


def async_iter(items: list[Any]):
    class _Iter:
        def __init__(self) -> None:
            self._items = list(items)

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self._items:
                return self._items.pop(0)
            raise StopAsyncIteration

    return _Iter()


@pytest.fixture
def http(monkeypatch) -> HttpRouterFake:
    router = HttpRouterFake()
    monkeypatch.setattr(tw.httpx, "AsyncClient", lambda *a, **kw: router)  # noqa: ARG005
    return router


@pytest.fixture
def redis() -> FakeRedis:
    return FakeRedis()


@pytest.fixture
def client(redis) -> Twitch:
    return Twitch(redis)


def user_stub(twitch_id: str = "123456", login: str = "chan") -> SimpleNamespace:
    return SimpleNamespace(twitch_id=twitch_id, login_name=login)


class TestAppAccessToken:
    async def test_cache_hit_no_http(self, client, redis, http):
        redis.values[tw._APP_TOKEN_REDIS_KEY] = "cached-token"
        assert await client._get_app_access_token() == "cached-token"
        assert http.requests == []

    async def test_fetch_and_cache(self, client, redis, http):
        token = await client._get_app_access_token()
        assert token == "app-token"
        assert redis.values[tw._APP_TOKEN_REDIS_KEY] == "app-token"
        assert redis.ttls[tw._APP_TOKEN_REDIS_KEY] == tw._APP_TOKEN_TTL
        token_req = http.requests[0]
        assert token_req["url"] == tw._OAUTH_TOKEN_URL
        assert token_req["data"]["grant_type"] == "client_credentials"
        assert set(token_req["data"]) == {"client_id", "client_secret", "grant_type"}
        assert "params" not in token_req  # секрет не в адресе запроса: адрес уходит в логи и атрибуты спана


class TestGetBotAuthToken:
    def test_not_started_returns_none(self, client):
        assert client.get_bot_auth_token() is None

    def test_returns_live_client_token(self, client):
        client._twitch = SimpleNamespace(get_user_auth_token=lambda: "live-token")
        assert client.get_bot_auth_token() == "live-token"


class TestSendMessages:
    async def test_raw_ok(self, client, http):
        client._twitch = SimpleNamespace(get_app_token=lambda: "bot-token")
        result = await client.send_chat_message_raw("111", "222", "hi", reply_parent_message_id="pm-1")
        assert result == {"message_id": "m1"}
        req = http.requests[0]
        assert req["json"] == {
            "broadcaster_id": "111",
            "sender_id": "222",
            "message": "hi",
            "reply_parent_message_id": "pm-1",
        }

    async def test_raw_error_raises(self, client, http):
        client._twitch = SimpleNamespace(get_app_token=lambda: "bot-token")
        http.chat_response = FakeResponse(500, {"error": "boom"})
        with pytest.raises(TwitchApiError) as exc_info:
            await client.send_chat_message_raw("111", "222", "hi")

        assert exc_info.value.status_code == 500
        assert "boom" in exc_info.value.message

    async def test_send_chat_message_fallback(self, client, http):
        client._twitch = SimpleNamespace(
            get_app_token=lambda: "bot-token",
            send_chat_message=AsyncMock(return_value="sent-via-sdk"),
        )
        http.chat_response = FakeResponse(500, {"error": "down"})

        result = await client.send_chat_message("111", "chan", "hi", reply_parent_message_id="pm", for_source_only=True)

        assert result == "sent-via-sdk"
        client._twitch.send_chat_message.assert_awaited_once_with(
            broadcaster_id="111",
            sender_id="957818216",
            message="hi",
            reply_parent_message_id="pm",
            for_source_only=True,
        )

    async def test_extension_message_truncated(self, client, http, monkeypatch):
        monkeypatch.setattr(tw.settings.twitch, "extension_id", "ext-1")
        monkeypatch.setattr(tw.settings.twitch, "extension_version", "2.0")
        long_text = "x" * 500

        await client.send_extension_chat_message("111", long_text)

        req = http.requests[0]
        assert req["url"] == "https://api.twitch.tv/helix/extensions/chat"
        assert req["params"] == {"broadcaster_id": "111"}
        assert len(req["json"]["text"]) == 280
        assert req["json"]["extension_id"] == "ext-1"
        assert req["headers"]["Client-Id"] == "ext-1"
        assert req["headers"]["Authorization"].startswith("Bearer ")


class TestStartup:
    async def test_startup_sets_client(self, client, monkeypatch):
        fake_tc = SimpleNamespace(set_user_authentication=AsyncMock())
        # Клиенты twitchAPI создаёт единственная фабрика; настоящий клиент пошёл бы в сеть.
        monkeypatch.setattr(tw, "_new_twitch_client", AsyncMock(return_value=fake_tc))

        await client.startup()

        assert client._twitch is fake_tc
        fake_tc.set_user_authentication.assert_awaited_once()


class TestGetSubscriptions:
    async def test_happy_path(self, client):
        subs = [make_sub("1", "stream.online", {"broadcaster_user_id": "5"})]
        client._twitch = SimpleNamespace(get_eventsub_subscriptions=AsyncMock(return_value=async_iter(subs)))
        assert await client.get_subscriptions() == subs

    async def test_unauthorized_reauth_retry(self, client, monkeypatch):
        calls = {"n": 0}

        async def get_subs():
            calls["n"] += 1
            if calls["n"] == 1:
                raise UnauthorizedException("expired")
            return async_iter([make_sub("2", "stream.offline", {})])

        fake_tc = SimpleNamespace(
            get_eventsub_subscriptions=get_subs,
            set_user_authentication=AsyncMock(),
        )

        async def factory() -> SimpleNamespace:
            return fake_tc

        monkeypatch.setattr(tw, "_new_twitch_client", factory)
        client._twitch = fake_tc

        result = await client.get_subscriptions()

        assert [s.id for s in result] == ["2"]
        assert fake_tc.set_user_authentication.await_count == 1


class TestSubscribeChatMessages:
    async def test_yields_per_user(self, client, http, monkeypatch):
        monkeypatch.setattr(tw.settings.twitch, "webhook_secret", __import__("pydantic").SecretStr("whsec"))
        monkeypatch.setattr(
            tw.settings.twitch, "reward_redemption_webhook", "https://cb.example.com/twitch/reward-redemption"
        )
        user1 = user_stub("111", "one")
        user2 = user_stub("222", "two")
        responses = [FakeResponse(200), FakeResponse(403, {"message": "no auth"})]

        async def post(url: str, **kwargs: Any) -> FakeResponse:
            http.requests.append({"url": url, **kwargs})
            if "oauth2/token" in url:
                return FakeResponse(200, {"access_token": "app-token"})
            return responses.pop(0)

        http.post = post  # type: ignore[method-assign]

        results = [item async for item in client.subscribe_chat_messages(user1, user2)]

        assert results[0] == (user1, True, {})
        assert results[1] == (user2, False, {"message": "no auth"})
        sub_req = http.requests[1]
        assert sub_req["json"]["type"] == "channel.chat.message"
        assert sub_req["json"]["condition"] == {"broadcaster_user_id": "111", "user_id": "957818216"}
        assert sub_req["json"]["transport"]["callback"] == "https://cb.example.com/twitch/reward-redemption/111"


class TestEventSubSubscribes:
    @pytest.fixture
    def cached_token(self, redis):
        redis.values[tw._APP_TOKEN_REDIS_KEY] = "cached"
        return redis

    @pytest.mark.parametrize(
        ("method_name", "sub_type", "condition_key"),
        [
            ("subscribe_follow", "channel.follow", "broadcaster_user_id"),
            ("subscribe_subscribe", "channel.subscribe", "broadcaster_user_id"),
            ("subscribe_subscription_message", "channel.subscription.message", "broadcaster_user_id"),
            ("subscribe_stream_online", "stream.online", "broadcaster_user_id"),
            ("subscribe_stream_offline", "stream.offline", "broadcaster_user_id"),
            ("subscribe_raid", "channel.raid", "to_broadcaster_user_id"),
        ],
    )
    async def test_subscribe_payload(
        self, client, http, cached_token, monkeypatch, method_name, sub_type, condition_key
    ):
        monkeypatch.setattr(tw.settings.twitch, "webhook_secret", __import__("pydantic").SecretStr("whsec"))
        monkeypatch.setattr(
            tw.settings.twitch, "reward_redemption_webhook", "https://cb.example.com/twitch/reward-redemption"
        )
        method = getattr(client, method_name)
        await method(user_stub("777"))
        req = http.requests[0]
        assert req["json"]["type"] == sub_type
        assert req["json"]["condition"][condition_key] == "777"
        assert req["headers"]["Authorization"].startswith("Bearer ")

    async def test_subscribe_http_error_raises(self, client, http, redis):
        redis.values[tw._APP_TOKEN_REDIS_KEY] = "cached"
        http.eventsub_response = FakeResponse(409, {"error": "conflict"})
        with pytest.raises(RuntimeError, match="409"):
            await client.subscribe_stream_online(user_stub("1"))

    async def test_subscribe_reward_payload(self, client, http):
        reward_id = uuid4()
        result = await client.subscribe_reward(user_stub("111"), reward_id)
        assert result == {"id": "sub-1"}
        sub_req = http.requests[1]
        assert sub_req["json"]["type"] == "channel.channel_points_custom_reward_redemption.add"
        assert sub_req["json"]["condition"] == {"broadcaster_user_id": "111", "reward_id": str(reward_id)}


class HttpErrorFake(FakeResponse):
    """raise_for_status бросает настоящий httpx.HTTPStatusError (как httpx.Response)."""

    def raise_for_status(self) -> None:
        request = httpx.Request("POST", "https://api.twitch.tv/helix/eventsub/subscriptions")
        raise httpx.HTTPStatusError(
            f"HTTP {self.status_code}", request=request, response=httpx.Response(self.status_code, request=request)
        )


class ChannelRewardsHttpFake(HttpRouterFake):
    """POST создаёт подписку «на все награды», GET листает подписки по страницам.

    Отыгрывает правила Helix (dev.twitch.tv/docs/api/reference#get-eventsub-subscriptions):
    в запросе — ровно один фильтр, параметра ``first`` нет; фильтр ``user_id`` возвращает
    все подписки, где канал упомянут в условии (в том числе подписки на отдельные награды
    и других типов), фильтр ``type`` — все подписки приложения этого типа.
    """

    FILTERS = ("type", "status", "user_id", "subscription_id", "conduit_id")

    def __init__(self, pages: list[list[dict[str, Any]]], create_status: int = 200) -> None:
        super().__init__()
        self.pages = list(pages)
        self.create_status = create_status
        self.get_requests: list[dict[str, Any]] = []

    async def post(self, url: str, **kwargs: Any) -> FakeResponse:
        self.requests.append({"url": url, **kwargs})
        if "oauth2/token" in url:
            return FakeResponse(200, {"access_token": "app-token", "expires_in": 3600})
        if self.create_status >= 400:
            return HttpErrorFake(self.create_status)
        return FakeResponse(200, {"data": [{"id": "sub-new", "status": "enabled"}], "total": 1, "total_cost": 0})

    async def get(self, url: str, **kwargs: Any) -> FakeResponse:
        params = kwargs.get("params") or {}
        filters = [name for name in self.FILTERS if name in params]
        if len(filters) > 1:
            return FakeResponse(400, {"error": "The request may specify only one filter query parameter."})
        if "first" in params:
            return FakeResponse(400, {"error": "Invalid parameter: first"})
        self.get_requests.append({"url": url, "params": dict(params), "filter": filters[0]})
        page = self.pages.pop(0) if self.pages else []
        cursor = "next-cursor" if self.pages else ""
        return FakeResponse(200, {"data": page, "pagination": {"cursor": cursor}, "total": len(page)})


def _helix_sub(sub_id: str, channel: str, *, reward_id: str | None = None) -> dict[str, Any]:
    condition: dict[str, str] = {"broadcaster_user_id": channel}
    if reward_id is not None:
        condition["reward_id"] = reward_id
    return {
        "id": sub_id,
        "status": "enabled",
        "type": "channel.channel_points_custom_reward_redemption.add",
        "condition": condition,
    }


def _foreign_sub(sub_id: str, sub_type: str, condition: dict[str, str]) -> dict[str, Any]:
    """Подписка другого типа: приходит по фильтру user_id, если канал упомянут в условии."""
    return {"id": sub_id, "status": "enabled", "type": sub_type, "condition": condition}


class TestChannelRewardSubscription:
    """Подписка «на все награды» для SSE-канала reward (services/reward_eventsub.py)."""

    @pytest.fixture
    def cached_token(self, redis):
        redis.values[tw._APP_TOKEN_REDIS_KEY] = "cached"
        return redis

    async def test_subscribe_sends_channel_wide_condition(self, client, cached_token, monkeypatch):
        monkeypatch.setattr(tw.settings.twitch, "webhook_secret", __import__("pydantic").SecretStr("whsec"))
        monkeypatch.setattr(
            tw.settings.twitch, "reward_redemption_webhook", "https://cb.example.com/twitch/reward-redemption"
        )
        router = ChannelRewardsHttpFake([])
        monkeypatch.setattr(tw.httpx, "AsyncClient", lambda *a, **kw: router)

        sub_id = await client.subscribe_channel_rewards("123")

        assert sub_id == "sub-new"  # id подписки — из data[0] ответа Helix
        req = router.requests[0]
        assert req["url"] == "https://api.twitch.tv/helix/eventsub/subscriptions"
        assert req["json"]["type"] == "channel.channel_points_custom_reward_redemption.add"
        assert req["json"]["version"] == "1"
        assert req["json"]["condition"] == {"broadcaster_user_id": "123"}  # без reward_id — все награды
        assert req["json"]["transport"]["callback"] == "https://cb.example.com/twitch/reward-redemption/123"
        assert req["headers"]["Authorization"] == "Bearer cached"

    async def test_find_filters_and_paginates(self, client, cached_token, monkeypatch):
        mine = [_helix_sub("sub-a", "123"), _helix_sub("sub-b", "123", reward_id=str(uuid4()))]
        foreign = [
            _helix_sub("sub-c", "999"),
            _helix_sub("sub-d", "123"),
            _foreign_sub("sub-e", "channel.subscribe", {"broadcaster_user_id": "123", "user_id": "777"}),
        ]
        router = ChannelRewardsHttpFake([mine, foreign])
        monkeypatch.setattr(tw.httpx, "AsyncClient", lambda *a, **kw: router)

        found = await client.find_channel_reward_subscriptions("123")

        # Подписка на отдельную награду, чужой канал и другой тип отсеяны; вторая страница дочитана.
        assert [sub["id"] for sub in found] == ["sub-a", "sub-d"]
        assert [req["params"] for req in router.get_requests] == [
            {"user_id": "123"},
            {"user_id": "123", "after": "next-cursor"},
        ]

    async def test_find_all_channels_for_reconcile(self, client, cached_token, monkeypatch):
        # По фильтру type приходят и подписки на отдельные награды — они не «на все награды».
        page = [
            _helix_sub("sub-a", "123"),
            _helix_sub("sub-c", "999"),
            _helix_sub("sub-tts", "555", reward_id=str(uuid4())),
        ]
        router = ChannelRewardsHttpFake([page])
        monkeypatch.setattr(tw.httpx, "AsyncClient", lambda *a, **kw: router)

        found = await client.find_channel_reward_subscriptions()

        assert [sub["id"] for sub in found] == ["sub-a", "sub-c"]
        assert router.get_requests[0]["params"] == {"type": "channel.channel_points_custom_reward_redemption.add"}

    @pytest.mark.parametrize("twitch_id", ["123", None])
    async def test_find_sends_exactly_one_filter(self, client, cached_token, monkeypatch, twitch_id):
        """Helix отвечает 400 на два фильтра и не знает ``first`` — фейк повторяет эти правила."""
        router = ChannelRewardsHttpFake([[_helix_sub("sub-a", "123")]])
        monkeypatch.setattr(tw.httpx, "AsyncClient", lambda *a, **kw: router)

        found = await client.find_channel_reward_subscriptions(twitch_id)

        assert [sub["id"] for sub in found] == ["sub-a"]
        assert len(router.get_requests) == 1
        assert router.get_requests[0]["filter"] in ("type", "user_id")

    async def test_subscribe_conflict_propagates_as_http_error(self, client, cached_token, monkeypatch):
        router = ChannelRewardsHttpFake([], create_status=409)
        monkeypatch.setattr(tw.httpx, "AsyncClient", lambda *a, **kw: router)

        with pytest.raises(httpx.HTTPStatusError) as exc:
            await client.subscribe_channel_rewards("123")

        assert exc.value.response.status_code == 409


class TestUnsubscribes:
    async def test_unsubscribe_by_type_removes_duplicates(self, client):
        subs = [
            make_sub("s1", "stream.online", {"broadcaster_user_id": "111"}),
            make_sub("s2", "stream.online", {"broadcaster_user_id": "111"}),  # дубль
            make_sub("s3", "stream.online", {"broadcaster_user_id": "222"}),
            make_sub("s4", "stream.offline", {"broadcaster_user_id": "111"}),
        ]
        delete = AsyncMock()
        client._twitch = SimpleNamespace(
            get_eventsub_subscriptions=AsyncMock(return_value=async_iter(subs)),
            delete_eventsub_subscription=delete,
        )

        assert await client.unsubscribe_by_type(user_stub("111"), "stream.online") is True
        assert [c.kwargs.get("subscription_id") or c.args[0] for c in delete.await_args_list] == ["s1", "s2"]

    async def test_unsubscribe_by_type_raid_condition(self, client):
        subs = [make_sub("s1", "channel.raid", {"to_broadcaster_user_id": "111"})]
        delete = AsyncMock()
        client._twitch = SimpleNamespace(
            get_eventsub_subscriptions=AsyncMock(return_value=async_iter(subs)),
            delete_eventsub_subscription=delete,
        )
        assert await client.unsubscribe_by_type(user_stub("111"), "channel.raid") is True

    async def test_unsubscribe_by_type_nothing(self, client):
        client._twitch = SimpleNamespace(
            get_eventsub_subscriptions=AsyncMock(return_value=async_iter([])),
            delete_eventsub_subscription=AsyncMock(),
        )
        assert await client.unsubscribe_by_type(user_stub("111"), "stream.online") is False

    @pytest.mark.parametrize(
        ("method", "sub_type"),
        [
            ("unsubscribe_stream_online", "stream.online"),
            ("unsubscribe_stream_offline", "stream.offline"),
        ],
    )
    async def test_stream_unsubscribe(self, client, method, sub_type):
        subs = [make_sub("s1", sub_type, {"broadcaster_user_id": "111"})]
        delete = AsyncMock()
        client._twitch = SimpleNamespace(
            get_eventsub_subscriptions=AsyncMock(return_value=async_iter(subs)),
            delete_eventsub_subscription=delete,
        )
        assert await getattr(client, method)(user_stub("111")) is True
        delete.assert_awaited_once_with("s1")

    async def test_unsubscribe_raid_by_user(self, client):
        subs = [make_sub("s1", "channel.raid", {"to_broadcaster_user_id": "111"})]
        delete = AsyncMock()
        client._twitch = SimpleNamespace(
            get_eventsub_subscriptions=AsyncMock(return_value=async_iter(subs)),
            delete_eventsub_subscription=delete,
        )
        assert await client.unsubscribe_raid(user=user_stub("111")) is True

    async def test_unsubscribe_raid_by_id(self, client):
        delete = AsyncMock()
        client._twitch = SimpleNamespace(delete_eventsub_subscription=delete)
        assert await client.unsubscribe_raid(subscription_id="sub-x") is True
        delete.assert_awaited_once_with("sub-x")

    async def test_unsubscribe_raid_requires_exactly_one_arg(self, client):
        with pytest.raises(ValueError):
            await client.unsubscribe_raid()
        with pytest.raises(ValueError):
            await client.unsubscribe_raid(user=user_stub("1"), subscription_id="s")


class FakeUserClient:
    def __init__(self, rewards=None, subs=None, raise_on_rewards=None):
        self._rewards = rewards or []
        self._subs = subs or []
        self._raise = raise_on_rewards
        self.get_custom_reward = AsyncMock(side_effect=self._get_rewards)
        self.update_custom_reward = AsyncMock()
        self.delete_custom_reward = AsyncMock()
        self.get_eventsub_subscriptions = AsyncMock(return_value=SimpleNamespace(data=self._subs))
        self.delete_eventsub_subscription = AsyncMock()

    async def _get_rewards(self, *args: Any, **kwargs: Any):
        if self._raise:
            raise self._raise
        return self._rewards


def reward_stub(enabled=True, input_required=True, skip_queue=False) -> SimpleNamespace:
    return SimpleNamespace(
        is_enabled=enabled,
        is_user_input_required=input_required,
        should_redemptions_skip_request_queue=skip_queue,
    )


@pytest.fixture
def patch_user_client(monkeypatch):
    def _patch(fake: FakeUserClient):
        async def factory(user, scope=None):  # noqa: ARG001
            return fake

        monkeypatch.setattr(tw, "_user_twitch_client", factory)
        return fake

    return _patch


class TestValidateRewardSubscription:
    async def test_reward_not_found_404(self, patch_user_client):
        patch_user_client(FakeUserClient(raise_on_rewards=TwitchResourceNotFound()))
        assert await Twitch.validate_reward_subscription(user_stub(), "r1") == [RewardProblem.REWARD_MISSING]

    async def test_reward_empty_list(self, patch_user_client):
        patch_user_client(FakeUserClient(rewards=[]))
        assert await Twitch.validate_reward_subscription(user_stub(), "r1") == [RewardProblem.REWARD_MISSING]

    async def test_reward_flags_problems(self, patch_user_client):
        patch_user_client(FakeUserClient(rewards=[reward_stub(enabled=False, input_required=False, skip_queue=True)]))
        problems = await Twitch.validate_reward_subscription(user_stub(), "r1")
        assert RewardProblem.REWARD_DISABLED in problems
        assert RewardProblem.USER_INPUT_DISABLED in problems
        assert RewardProblem.SKIP_REQUEST_QUEUE in problems

    async def test_enabled_subscription_ok(self, patch_user_client):
        subs = [
            make_sub(
                "s1",
                "channel.channel_points_custom_reward_redemption.add",
                {"broadcaster_user_id": "123456", "reward_id": "r1"},
                status="enabled",
            )
        ]
        patch_user_client(FakeUserClient(rewards=[reward_stub()], subs=subs))
        assert await Twitch.validate_reward_subscription(user_stub(), "r1") == []

    async def test_disabled_subscription(self, patch_user_client):
        subs = [
            make_sub(
                "s1",
                "channel.channel_points_custom_reward_redemption.add",
                {"broadcaster_user_id": "123456", "reward_id": "r1"},
                status="disabled",
            )
        ]
        patch_user_client(FakeUserClient(rewards=[reward_stub()], subs=subs))
        assert await Twitch.validate_reward_subscription(user_stub(), "r1") == [RewardProblem.SUBSCRIPTION_NOT_ACTIVE]

    async def test_no_subscription(self, patch_user_client):
        subs = [
            make_sub(
                "s2",
                "channel.channel_points_custom_reward_redemption.add",
                {"broadcaster_user_id": "123456", "reward_id": "other"},
            )
        ]
        patch_user_client(FakeUserClient(rewards=[reward_stub()], subs=subs))
        assert await Twitch.validate_reward_subscription(user_stub(), "r1") == [RewardProblem.SUBSCRIPTION_MISSING]


class TestUpdateReward:
    async def test_reward_missing_raises(self, client, patch_user_client):
        patch_user_client(FakeUserClient(rewards=[]))
        with pytest.raises(TwitchResourceNotFound):
            await client.update_reward(
                user_stub(),
                uuid4(),
                is_enabled=True,
                is_user_input_required=True,
                should_redemptions_skip_request_queue=False,
            )

    async def test_disabled_sub_resubscribed(self, client, patch_user_client, monkeypatch):
        reward_id = uuid4()
        subs = [
            make_sub(
                "s1",
                "channel.channel_points_custom_reward_redemption.add",
                {"broadcaster_user_id": "123456", "reward_id": str(reward_id)},
                status="disabled",
            )
        ]
        fake = patch_user_client(FakeUserClient(rewards=[reward_stub()], subs=subs))
        called = {}

        async def fake_subscribe(user, reward_id):  # noqa: ARG001
            called["ok"] = True

        monkeypatch.setattr(client, "subscribe_reward", fake_subscribe)
        client._subscriptions_cache = (tw.time.monotonic(), [])  # список уже читался

        await client.update_reward(
            user_stub(),
            reward_id,
            is_enabled=True,
            is_user_input_required=True,
            should_redemptions_skip_request_queue=False,
        )

        fake.delete_eventsub_subscription.assert_awaited_once_with("s1")
        assert called.get("ok") is True
        assert client._subscriptions_cache is None  # подписка снята — список читается заново

    async def test_disabled_sub_delete_failure_still_drops_subscriptions_cache(
        self, client, patch_user_client, monkeypatch
    ):
        """Удаление дошло до Twitch, а ответ потерялся: кэш не должен остаться со снятой подпиской."""
        reward_id = uuid4()
        subs = [
            make_sub(
                "s1",
                "channel.channel_points_custom_reward_redemption.add",
                {"broadcaster_user_id": "123456", "reward_id": str(reward_id)},
                status="disabled",
            )
        ]
        fake = patch_user_client(FakeUserClient(rewards=[reward_stub()], subs=subs))
        fake.delete_eventsub_subscription = AsyncMock(side_effect=httpx.ConnectError("reply lost"))
        monkeypatch.setattr(client, "subscribe_reward", AsyncMock())
        client._subscriptions_cache = (tw.time.monotonic(), [])

        with pytest.raises(httpx.ConnectError):
            await client.update_reward(
                user_stub(),
                reward_id,
                is_enabled=True,
                is_user_input_required=True,
                should_redemptions_skip_request_queue=False,
            )

        assert client._subscriptions_cache is None

    async def test_enabled_sub_kept(self, client, patch_user_client, monkeypatch):
        reward_id = uuid4()
        subs = [
            make_sub(
                "s1",
                "channel.channel_points_custom_reward_redemption.add",
                {"broadcaster_user_id": "123456", "reward_id": str(reward_id)},
                status="enabled",
            )
        ]
        fake = patch_user_client(FakeUserClient(rewards=[reward_stub()], subs=subs))
        monkeypatch.setattr(client, "subscribe_reward", AsyncMock())

        await client.update_reward(
            user_stub(),
            reward_id,
            is_enabled=True,
            is_user_input_required=True,
            should_redemptions_skip_request_queue=False,
        )

        fake.delete_eventsub_subscription.assert_not_awaited()

    async def test_cost_passed_to_update(self, client, patch_user_client, monkeypatch):
        reward_id = uuid4()
        subs = [
            make_sub(
                "s1",
                "channel.channel_points_custom_reward_redemption.add",
                {"broadcaster_user_id": "123456", "reward_id": str(reward_id)},
            )
        ]
        fake = patch_user_client(FakeUserClient(rewards=[reward_stub()], subs=subs))

        await client.update_reward(
            user_stub(),
            reward_id,
            is_enabled=True,
            is_user_input_required=True,
            should_redemptions_skip_request_queue=False,
            cost=5000,
        )

        kwargs = fake.update_custom_reward.await_args.kwargs
        assert kwargs["cost"] == 5000

    async def test_cost_omitted_when_none(self, client, patch_user_client):
        reward_id = uuid4()
        subs = [
            make_sub(
                "s1",
                "channel.channel_points_custom_reward_redemption.add",
                {"broadcaster_user_id": "123456", "reward_id": str(reward_id)},
            )
        ]
        fake = patch_user_client(FakeUserClient(rewards=[reward_stub()], subs=subs))

        await client.update_reward(
            user_stub(),
            reward_id,
            is_enabled=True,
            is_user_input_required=True,
            should_redemptions_skip_request_queue=False,
        )

        assert "cost" not in fake.update_custom_reward.await_args.kwargs


class TestGetReward:
    async def test_returns_reward(self, patch_user_client):
        reward = reward_stub()
        patch_user_client(FakeUserClient(rewards=[reward]))
        assert await Twitch.get_reward(user_stub(), "r1") is reward

    async def test_not_found_returns_none(self, patch_user_client):
        patch_user_client(FakeUserClient(raise_on_rewards=TwitchResourceNotFound()))
        assert await Twitch.get_reward(user_stub(), "r1") is None

    async def test_empty_list_returns_none(self, patch_user_client):
        patch_user_client(FakeUserClient(rewards=[]))
        assert await Twitch.get_reward(user_stub(), "r1") is None


class TestFixRewardAutofulfill:
    async def test_not_found_false(self, patch_user_client):
        patch_user_client(FakeUserClient(raise_on_rewards=TwitchResourceNotFound()))
        assert await Twitch.fix_reward_autofulfill(user_stub(), "r1") is False

    async def test_already_disabled_false(self, patch_user_client):
        fake = patch_user_client(FakeUserClient(rewards=[reward_stub(skip_queue=False)]))
        assert await Twitch.fix_reward_autofulfill(user_stub(), "r1") is False
        fake.update_custom_reward.assert_not_awaited()

    async def test_enabled_gets_disabled(self, patch_user_client):
        fake = patch_user_client(FakeUserClient(rewards=[reward_stub(skip_queue=True)]))
        assert await Twitch.fix_reward_autofulfill(user_stub(), "r1") is True
        fake.update_custom_reward.assert_awaited_once_with("123456", "r1", should_redemptions_skip_request_queue=False)


class TestModerationAndHelpers:
    async def test_shoutout(self, client, monkeypatch):
        client._twitch = SimpleNamespace(get_user_auth_token=lambda: "bot-token")
        calls = []

        class FakeAsyncClient:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def post(self, url, **kwargs):
                calls.append((url, kwargs))
                return httpx.Response(204)

        monkeypatch.setattr(tw.httpx, "AsyncClient", FakeAsyncClient)

        result = await client.shoutout(user_stub("111"), 222)

        assert result.status is ShoutoutStatus.SUCCESS
        url, kwargs = calls[0]
        assert url == "https://api.twitch.tv/helix/chat/shoutouts"
        assert kwargs["params"] == {
            "from_broadcaster_id": "111",
            "to_broadcaster_id": "222",
            "moderator_id": "957818216",
        }
        assert kwargs["headers"]["Authorization"] == "Bearer bot-token"

    def test_shoutout_parses_rate_limited(self):
        result = Twitch._parse_shoutout_response(httpx.Response(429, headers={"Ratelimit-Reset": "1893456000"}))
        assert result.status is ShoutoutStatus.RATE_LIMITED
        assert result.retry_at == 1893456000.0
        assert result.http_status == 429

    def test_shoutout_parses_error_statuses(self):
        cases = [
            (httpx.Response(204), ShoutoutStatus.SUCCESS),
            (httpx.Response(429), ShoutoutStatus.RATE_LIMITED),  # без заголовка reset
            (
                httpx.Response(429, headers={"Ratelimit-Reset": "1893456000"}, json={"message": "Too Many Requests"}),
                ShoutoutStatus.RATE_LIMITED,
            ),
            (
                httpx.Response(
                    429,
                    json={
                        "message": "The broadcaster exceeded the number of Shoutouts "
                        "they may send the same broadcaster within a given window."
                    },
                ),
                ShoutoutStatus.SAME_TARGET,
            ),
            (
                httpx.Response(
                    400, json={"message": "The broadcaster is not streaming live or does not have one or more viewers."}
                ),
                ShoutoutStatus.NOT_LIVE,
            ),
            (
                httpx.Response(400, json={"message": "The requesting user must be a channel moderator."}),
                ShoutoutStatus.NOT_MODERATOR,
            ),
            (
                httpx.Response(
                    403, json={"message": "The user in moderator_id is not one of the broadcaster's moderators."}
                ),
                ShoutoutStatus.NOT_MODERATOR,
            ),
            # 403 "may not send the specified broadcaster" — не кулдаун цели, ошибка как есть
            (
                httpx.Response(
                    403, json={"message": "The broadcaster may not send the specified broadcaster a Shoutout."}
                ),
                ShoutoutStatus.ERROR,
            ),
            (httpx.Response(401, json={"message": "Unauthorized"}), ShoutoutStatus.ERROR),
            (httpx.Response(500, json={"message": "Internal Server Error"}), ShoutoutStatus.ERROR),
            (httpx.Response(400, text="not-json"), ShoutoutStatus.ERROR),  # не-JSON тело
            (httpx.Response(400, json=["not", "dict"]), ShoutoutStatus.ERROR),  # JSON-массив
        ]
        for resp, expected in cases:
            result = Twitch._parse_shoutout_response(resp)
            assert result.status is expected, f"{resp.status_code}: {result.message}"

    async def test_shoutout_401_refreshes_token_and_retries(self, client, monkeypatch):
        holder = {"token": "stale"}
        responses = [
            httpx.Response(401, json={"message": "Unauthorized"}),
            httpx.Response(204),
        ]
        calls = []

        class FakeAsyncClient:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def post(self, url, **kwargs):
                calls.append(kwargs)
                return responses.pop(0)

        async def fake_refresh():
            holder["token"] = "fresh"

        client._twitch = SimpleNamespace(
            get_user_auth_token=lambda: holder["token"],
            refresh_used_token=fake_refresh,
        )
        monkeypatch.setattr(tw.httpx, "AsyncClient", FakeAsyncClient)

        result = await client.shoutout(user_stub("111"), 222)

        assert result.status is ShoutoutStatus.SUCCESS
        assert len(calls) == 2
        assert calls[0]["headers"]["Authorization"] == "Bearer stale"
        assert calls[1]["headers"]["Authorization"] == "Bearer fresh"

    async def test_shoutout_401_refresh_failed_no_retry(self, client, monkeypatch):
        calls = []

        class FakeAsyncClient:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def post(self, url, **kwargs):
                calls.append(kwargs)
                return httpx.Response(401, json={"message": "Unauthorized"})

        async def broken_refresh():
            raise RuntimeError("oauth down")

        client._twitch = SimpleNamespace(
            get_user_auth_token=lambda: "stale",
            refresh_used_token=broken_refresh,
        )
        monkeypatch.setattr(tw.httpx, "AsyncClient", FakeAsyncClient)

        result = await client.shoutout(user_stub("111"), 222)

        assert result.status is ShoutoutStatus.ERROR
        assert result.http_status == 401
        assert len(calls) == 1

    async def test_shoutout_401_refresh_ok_but_still_401(self, client, monkeypatch):
        holder = {"token": "stale"}
        responses = [
            httpx.Response(401, json={"message": "Unauthorized"}),
            httpx.Response(401, json={"message": "Unauthorized"}),
        ]
        calls = []

        class FakeAsyncClient:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def post(self, url, **kwargs):
                calls.append(kwargs)
                return responses.pop(0)

        async def fake_refresh():
            holder["token"] = "fresh"

        client._twitch = SimpleNamespace(
            get_user_auth_token=lambda: holder["token"],
            refresh_used_token=fake_refresh,
        )
        monkeypatch.setattr(tw.httpx, "AsyncClient", FakeAsyncClient)

        result = await client.shoutout(user_stub("111"), 222)

        assert result.status is ShoutoutStatus.ERROR
        assert result.http_status == 401
        assert len(calls) == 2  # ретрай был, но 401 повторился — больше не пытаемся

    async def test_shoutout_401_refresh_timeout_gives_up(self, client, monkeypatch):
        monkeypatch.setattr(tw, "_SHOUTOUT_REFRESH_TIMEOUT", 0.05)
        calls = []

        class FakeAsyncClient:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def post(self, url, **kwargs):
                calls.append(kwargs)
                return httpx.Response(401, json={"message": "Unauthorized"})

        async def slow_refresh():
            await asyncio.sleep(0.3)  # дольше таймаута 0.05с

        client._twitch = SimpleNamespace(
            get_user_auth_token=lambda: "stale",
            refresh_used_token=slow_refresh,
        )
        monkeypatch.setattr(tw.httpx, "AsyncClient", FakeAsyncClient)

        result = await client.shoutout(user_stub("111"), 222)

        assert result.status is ShoutoutStatus.ERROR
        assert result.http_status == 401
        assert len(calls) == 1
        # shield-задача refresh'а не отменялась — даём ей докрутиться, чтобы не текла в общий loop
        await asyncio.sleep(0.35)

    async def test_send_warning(self, client):
        client._twitch = SimpleNamespace(warn_chat_user=AsyncMock())
        await client.send_warning(user_stub("111"), "999", reason="spam")
        client._twitch.warn_chat_user.assert_awaited_once_with(
            broadcaster_id="111", moderator_id="957818216", user_id="999", reason="spam"
        )

    async def test_delete_message(self, client):
        client._twitch = SimpleNamespace(delete_chat_message=AsyncMock())
        await client.delete_message(user_stub("111"), "msg-1")
        client._twitch.delete_chat_message.assert_awaited_once_with(
            broadcaster_id="111", moderator_id="957818216", message_id="msg-1"
        )

    async def test_delete_reward(self, patch_user_client):
        fake = patch_user_client(FakeUserClient())
        await Twitch.delete_reward(user_stub("111"), "r1")
        fake.delete_custom_reward.assert_awaited_once_with("111", "r1")

    async def test_disable_reward(self, patch_user_client):
        fake = patch_user_client(FakeUserClient())
        await Twitch.disable_reward(user_stub("111"), "r1")
        fake.update_custom_reward.assert_awaited_once_with("111", "r1", is_enabled=False)

    async def test_get_followers_count(self, client):
        client._twitch = SimpleNamespace(get_channel_followers=AsyncMock(return_value=SimpleNamespace(total=42)))
        assert await client.get_followers_count(user_stub("111")) == 42

    async def test_check_user_follows_admin(self, client):
        client._twitch = SimpleNamespace(get_channel_followers=AsyncMock(return_value=SimpleNamespace(data=[object()])))
        assert await client.check_user_follows_admin("1", "2") is True

    async def test_get_bot_user_by_login(self, client):
        async def get_users(logins):
            assert logins == ["target"]
            yield SimpleNamespace(login="target", id="42")

        client._twitch = SimpleNamespace(get_users=get_users)
        result = await client.get_bot_user_by_login("  @Target ")
        assert result.id == "42"

    async def test_get_bot_user_by_login_empty(self, client):
        client._twitch = SimpleNamespace(get_users=AsyncMock())
        assert await client.get_bot_user_by_login("   ") is None

    async def test_get_bot_user_by_login_not_found(self, client):
        async def no_users(logins):  # noqa: ARG001
            return
            yield  # pragma: no cover

        client._twitch = SimpleNamespace(get_users=no_users)
        assert await client.get_bot_user_by_login("ghost") is None

    async def test_get_streams(self, client):
        async def get_streams(user_login):
            for login in user_login:
                if login == "live":
                    yield SimpleNamespace(user_login="live", title="stream")

        client._twitch = SimpleNamespace(get_streams=get_streams)
        result = await client.get_streams(["live", "offline"])
        assert result["live"] is not None
        assert result["offline"] is None


class PatchRouterFake(HttpRouterFake):
    """Фейк httpx.AsyncClient с маршрутом PATCH /helix/channels."""

    def __init__(self, status_code: int = 204, message: str = "") -> None:
        super().__init__()
        self.patch_response = FakeResponse(status_code, {"message": message} if message else {})
        self.patch_requests: list[dict[str, Any]] = []

    async def patch(self, url: str, **kwargs: Any) -> FakeResponse:
        self.patch_requests.append({"url": url, **kwargs})
        return self.patch_response


@pytest.fixture
def user_token_service(monkeypatch) -> AsyncMock:
    get_token = AsyncMock(return_value="user-token")
    token_service = SimpleNamespace(get_valid_access_token=get_token)
    monkeypatch.setattr(tw, "get_container", lambda: SimpleNamespace(twitch_token_service=lambda: token_service))
    return get_token


def token_user() -> SimpleNamespace:
    return SimpleNamespace(twitch_id="123", login_name="chan", access_token="enc", refresh_token="enc")


class TestSetChannelGame:
    async def test_patch_with_streamer_token(self, client, monkeypatch, user_token_service):
        router = PatchRouterFake(204)
        monkeypatch.setattr(tw.httpx, "AsyncClient", lambda *a, **kw: router)

        result = await client.set_channel_game(token_user(), "512953")

        assert result.status == SetChannelGameStatus.SUCCESS
        user_token_service.assert_awaited_once()
        request = router.patch_requests[0]
        assert request["url"] == tw._CHANNELS_URL
        assert request["params"] == {"broadcaster_id": "123"}  # broadcaster_id обязан совпадать с токеном
        assert request["json"] == {"game_id": "512953"}
        assert request["headers"]["Authorization"] == "Bearer user-token"
        assert request["headers"]["Client-Id"] == tw.settings.twitch.client_id

    @pytest.mark.parametrize(
        ("status_code", "expected"),
        [
            (400, SetChannelGameStatus.INVALID_GAME),
            (401, SetChannelGameStatus.REAUTH_REQUIRED),
            (429, SetChannelGameStatus.RATE_LIMITED),
            (500, SetChannelGameStatus.ERROR),
        ],
    )
    async def test_error_statuses(self, client, monkeypatch, user_token_service, status_code, expected):
        router = PatchRouterFake(status_code, "nope")
        monkeypatch.setattr(tw.httpx, "AsyncClient", lambda *a, **kw: router)

        result = await client.set_channel_game(token_user(), "1")

        assert result.status == expected
        assert result.http_status == status_code
        assert result.message == "nope"

    async def test_missing_tokens(self, client, user_token_service):
        user = SimpleNamespace(twitch_id="123", login_name="chan", access_token="", refresh_token="")

        with pytest.raises(TwitchTokenExpiredError):
            await client.set_channel_game(user, "1")
        user_token_service.assert_not_awaited()


class TestSearchCategories:
    async def test_reads_only_requested_page(self, client):
        produced = 0

        async def search_categories(query, first):
            nonlocal produced
            for index in range(300):
                produced += 1
                yield SimpleNamespace(id=str(index), name=f"Category {index}")

        client._twitch = SimpleNamespace(search_categories=search_categories)

        categories = await client.search_categories("query", first=100)

        assert len(categories) == 100
        assert produced == 100  # генератор twitchAPI сам идёт по страницам — останавливаем


class TestTopStreamViewers:
    async def test_top_stream_of_category(self, client):
        calls = []

        async def get_streams(**kwargs):
            calls.append(kwargs)
            yield SimpleNamespace(viewer_count=42)
            yield SimpleNamespace(viewer_count=1)

        client._twitch = SimpleNamespace(get_streams=get_streams)

        assert await client.get_top_stream_viewers("511224") == 42
        assert calls == [{"game_id": ["511224"], "first": 20}]

    async def test_no_live_streams(self, client):
        async def get_streams(**kwargs):
            if False:
                yield SimpleNamespace(viewer_count=1)

        client._twitch = SimpleNamespace(get_streams=get_streams)

        assert await client.get_top_stream_viewers("511224") == 0


class _ClientSpy(SimpleNamespace):
    """Счётчик созданных httpx-клиентов: аргументы конструктора и сами экземпляры."""

    created: list[dict[str, Any]]
    instances: list[HttpRouterFake]


class TestSharedHttpClient:
    """Один httpx.AsyncClient на все прямые запросы к Helix: таймаут по умолчанию, соединения
    переиспользуются, закрывается при остановке приложения (``Twitch.close``)."""

    @staticmethod
    def _spy(monkeypatch) -> _ClientSpy:
        spy = _ClientSpy(created=[], instances=[])

        class CountingClient(HttpRouterFake):
            def __init__(self, **kwargs: Any) -> None:
                super().__init__()
                spy.created.append(kwargs)
                self.aclose = AsyncMock()
                spy.instances.append(self)

        monkeypatch.setattr(tw.httpx, "AsyncClient", CountingClient)
        return spy

    async def test_one_client_with_default_timeout_for_all_requests(self, monkeypatch):
        spy = self._spy(monkeypatch)
        client = Twitch(FakeRedis())
        client._twitch = SimpleNamespace(get_app_token=lambda: "bot-token")

        await client.send_chat_message_raw("111", "222", "hi")
        await client.send_extension_chat_message("111", "hello")
        await client._get_app_access_token()

        assert len(spy.created) == 1
        assert spy.created[0]["timeout"] == tw._HTTP_TIMEOUT
        # счётчик twitch_api_calls — event-hook клиента, а не патч httpx
        assert spy.created[0]["event_hooks"] == {"request": [li._count_twitch_request]}

    async def test_close_releases_client_and_next_request_gets_a_new_one(self, monkeypatch):
        spy = self._spy(monkeypatch)
        client = Twitch(FakeRedis())
        client._twitch = SimpleNamespace(get_app_token=lambda: "bot-token")
        await client.send_chat_message_raw("111", "222", "hi")
        first = spy.instances[0]

        await client.close()

        first.aclose.assert_awaited_once()
        await client.close()  # повторно — без ошибки
        first.aclose.assert_awaited_once()

        await client.send_chat_message_raw("111", "222", "hi again")
        assert len(spy.created) == 2


class TestSubscriptionsCache:
    """``get_subscriptions`` держит список несколько секунд (каждый вызов листает все подписки
    приложения), а созданная или снятая через клиент подписка сбрасывает его."""

    @staticmethod
    def _client(subs: list[Any]) -> tuple[Twitch, AsyncMock, AsyncMock]:
        client = Twitch(FakeRedis())
        fetch = AsyncMock(side_effect=lambda: async_iter(list(subs)))
        delete = AsyncMock()
        client._twitch = SimpleNamespace(get_eventsub_subscriptions=fetch, delete_eventsub_subscription=delete)
        return client, fetch, delete

    async def test_repeat_call_within_ttl_reads_cache(self):
        subs = [make_sub("s1", "stream.online", {"broadcaster_user_id": "1"})]
        client, fetch, _ = self._client(subs)

        first = await client.get_subscriptions()
        second = await client.get_subscriptions()

        assert [s.id for s in first] == ["s1"]
        assert first is not second  # каждому вызову — своя копия списка
        assert fetch.await_count == 1

    async def test_expired_cache_is_refetched(self):
        client, fetch, _ = self._client([make_sub("s1", "stream.online", {"broadcaster_user_id": "1"})])
        client._subscriptions_cache = (tw.time.monotonic() - tw._SUBSCRIPTIONS_CACHE_TTL - 1, [])

        assert [s.id for s in await client.get_subscriptions()] == ["s1"]

        assert fetch.await_count == 1

    async def test_unsubscribe_drops_cache(self):
        client, fetch, _ = self._client([make_sub("s1", "stream.online", {"broadcaster_user_id": "1"})])
        await client.get_subscriptions()

        assert await client.unsubscribe_stream_online(user_stub("1")) is True
        await client.get_subscriptions()

        assert fetch.await_count == 2  # после снятия подписки список читается заново

    async def test_unsubscribe_lists_subscriptions_once(self):
        subs = [
            make_sub("s1", "stream.online", {"broadcaster_user_id": "1"}),
            make_sub("s2", "stream.online", {"broadcaster_user_id": "1"}),
        ]
        client, fetch, delete = self._client(subs)

        assert await client.unsubscribe_stream_online(user_stub("1")) is True

        assert fetch.await_count == 1
        assert [c.args[0] for c in delete.await_args_list] == ["s1", "s2"]

    async def test_create_subscription_drops_cache(self, client, http):
        client._redis.values[tw._APP_TOKEN_REDIS_KEY] = "cached"
        fetch = AsyncMock(side_effect=lambda: async_iter([]))
        client._twitch = SimpleNamespace(get_eventsub_subscriptions=fetch)
        await client.get_subscriptions()

        await client.subscribe_stream_online(user_stub("1"))
        await client.get_subscriptions()

        assert fetch.await_count == 2


class TestSubscribeByType:
    """Подписка и отписка — по одному методу на все типы (реестр ``_EVENTSUB_KINDS``)."""

    async def test_unknown_type_is_a_programming_error(self, client):
        with pytest.raises(KeyError):
            await client.subscribe(user_stub("1"), "channel.mystery")

    async def test_raid_condition_keeps_to_broadcaster_key(self, client, http):
        client._redis.values[tw._APP_TOKEN_REDIS_KEY] = "cached"

        await client.subscribe_raid(user_stub("1"))

        assert http.requests[0]["json"]["condition"] == {"to_broadcaster_user_id": "1"}

    async def test_raid_unsubscribe_removes_duplicates(self):
        subs = [
            make_sub("s1", "channel.raid", {"to_broadcaster_user_id": "1"}),
            make_sub("s2", "channel.raid", {"to_broadcaster_user_id": "1"}),
            make_sub("s3", "channel.raid", {"to_broadcaster_user_id": "2"}),
        ]
        delete = AsyncMock()
        client = Twitch(FakeRedis())
        client._twitch = SimpleNamespace(
            get_eventsub_subscriptions=AsyncMock(return_value=async_iter(subs)),
            delete_eventsub_subscription=delete,
        )

        assert await client.unsubscribe_raid(user=user_stub("1")) is True

        assert [c.args[0] for c in delete.await_args_list] == ["s1", "s2"]

    @pytest.mark.parametrize("first_status", [409, 500])
    async def test_other_errors_are_not_retried(self, client, http, first_status):
        client._redis.values[tw._APP_TOKEN_REDIS_KEY] = "cached"
        http.eventsub_response = HttpErrorFake(first_status)

        with pytest.raises(httpx.HTTPStatusError) as caught:
            await client.subscribe_stream_online(user_stub("1"))

        assert caught.value.response.status_code == first_status  # статус смотрит вызывающий роутер
        assert [req["url"] for req in http.requests] == [tw._EVENTSUB_SUBSCRIPTIONS_URL]

    async def test_rejected_app_token_is_refreshed_and_request_retried_once(self, client, http):
        client._redis.values[tw._APP_TOKEN_REDIS_KEY] = "stale"
        replies = [FakeResponse(401, {"message": "Unauthorized"}), FakeResponse(200, {"id": "sub-new"})]

        async def post(url: str, **kwargs: Any) -> FakeResponse:
            http.requests.append({"url": url, **kwargs})
            if "oauth2/token" in url:
                return FakeResponse(200, {"access_token": "fresh"})
            return replies.pop(0)

        http.post = post  # type: ignore[method-assign]

        result = await client.subscribe_stream_online(user_stub("1"))

        assert result == {"id": "sub-new"}
        assert client._redis.values[tw._APP_TOKEN_REDIS_KEY] == "fresh"
        auths = [req["headers"]["Authorization"] for req in http.requests if "eventsub" in req["url"]]
        assert auths == ["Bearer stale", "Bearer fresh"]

    async def test_rejected_twice_is_raised(self, client, http):
        client._redis.values[tw._APP_TOKEN_REDIS_KEY] = "stale"
        http.eventsub_response = HttpErrorFake(401)

        with pytest.raises(httpx.HTTPStatusError) as caught:
            await client.subscribe_stream_online(user_stub("1"))

        assert caught.value.response.status_code == 401
        # ровно один повтор: свежий токен тоже отклонён — третьей попытки нет
        assert [req["url"] for req in http.requests] == [
            tw._EVENTSUB_SUBSCRIPTIONS_URL,
            tw._OAUTH_TOKEN_URL,
            tw._EVENTSUB_SUBSCRIPTIONS_URL,
        ]

        subs = [req for req in http.requests if "eventsub" in req["url"]]
        assert len(subs) == 2  # один повтор — не больше
