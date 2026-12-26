# ruff: noqa: S101, ARG001, ARG002
"""Юнит-тесты ClipsPollerService: поиск нового, курсоры, доставка через журнал."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from schemas.enums import ClipDeliveryStatus
from schemas.telegram import SendMessageRequest, SendVideoRequest
from services.clips_poller import _CURSOR_LAG, _FIRST_RUN_LOOKBACK, ClipsPollerService
from services.telegram_gateway import TelegramGateway

NOW = datetime(2026, 12, 17, 12, 0, 0)
CLIP_URL = "https://clips.twitch.tv/CleverClip"


def at(delta: timedelta) -> str:
    """ISO-время относительно NOW (клиповый формат, секунды)."""
    return (NOW + delta).strftime("%Y-%m-%dT%H:%M:%SZ")


def clip(clip_id: str, created_delta: timedelta, **extra: Any) -> dict[str, Any]:
    return {
        "id": clip_id,
        "url": f"https://clips.twitch.tv/{clip_id}",
        "title": f"Клип {clip_id}",
        "creator_id": "111",
        "creator_name": "Viewer",
        "broadcaster_id": "12345",
        "broadcaster_name": "Streamer",
        "video_id": "555",
        "game_id": "488191",
        "duration": 30,
        "created_at": at(created_delta),
        "thumbnail_url": f"https://clips-media-assets2.twitch.tv/{clip_id}-offset-0-preview-%{{width}}x%{{height}}.jpg",
        **extra,
    }


def highlight(video_id: str, key: str, *, created_at: str | None = None) -> dict[str, Any]:
    """Get Videos: created_at с наносекундами; published_at — ключ сортировки."""
    return {
        "id": video_id,
        "title": f"Момент {video_id}",
        "url": f"https://www.twitch.tv/videos/{video_id}",
        "user_id": "12345",
        "user_login": "streamer",
        "user_name": "Streamer",
        "duration": "12m34s",
        "created_at": created_at or "2026-12-17T11:00:00.123456789+00:00",
        "published_at": key,
    }


class FakeMQTT:
    def __init__(self, ok: bool = True) -> None:
        self.ok = ok
        self.published: list[tuple[str, Any, int]] = []

    async def publish(self, topic: str, payload: Any, *, qos: int = 0) -> bool:
        self.published.append((topic, payload, qos))
        return self.ok


class FakeSession:
    """Минимальная эмуляция AsyncSession для _update_last_*_date."""

    def __init__(self) -> None:
        self.statements: list[Any] = []
        self.committed = False

    async def __aenter__(self) -> "FakeSession":
        return self

    async def __aexit__(self, *args: Any) -> bool:
        return False

    async def execute(self, stmt: Any) -> None:
        self.statements.append(stmt)

    async def commit(self) -> None:
        self.committed = True

    def cursor_values(self) -> dict[str, datetime]:
        """last_clip_date / last_highlight_date из выполненных UPDATE."""
        values: dict[str, datetime] = {}
        for stmt in self.statements:
            compiled = stmt.compile(dialect=postgresql.dialect())
            values.update(compiled.params)
        return values


class FakeLedger:
    """Журнал в памяти: помнит, что записано, что отправлено."""

    def __init__(self) -> None:
        self.recorded: list[tuple[int, str, list[dict[str, Any]]]] = []
        self.open_rows: list[SimpleNamespace] = []
        self.published_ids: list[int] = []
        self.expired = 0
        self.expire_calls: list[datetime] = []

    async def expire_overdue(self, now: datetime) -> int:
        self.expire_calls.append(now)
        return self.expired

    async def record(self, user_id: int, kind: str, items: list[dict[str, Any]]) -> int:
        known = {(u, k, i["twitch_id"]) for u, k, recorded in self.recorded for i in recorded}
        fresh = [i for i in items if (user_id, kind, i["twitch_id"]) not in known]
        self.recorded.append((user_id, kind, fresh))
        return len(fresh)

    async def due(self, user_id: int, now: datetime) -> list[SimpleNamespace]:
        return list(self.open_rows)

    async def mark_published(self, delivery_id: int, now: datetime) -> None:
        self.published_ids.append(delivery_id)

    def recorded_ids(self, kind: str) -> list[str]:
        return [i["twitch_id"] for _, k, recorded in self.recorded if k == kind for i in recorded]


def build_service(
    mqtt: FakeMQTT | None = None, ledger: FakeLedger | None = None, session: FakeSession | None = None
) -> ClipsPollerService:
    service = object.__new__(ClipsPollerService)
    service._db_session_factory = lambda: session or FakeSession()
    service._token_service = None
    service._telegram = TelegramGateway(mqtt or FakeMQTT())
    service._ledger = ledger or FakeLedger()
    service._meta_resolver = SimpleNamespace(resolve_clips=_async_dict({}))
    return service


def build_user(login: str = "streamer") -> SimpleNamespace:
    return SimpleNamespace(id=7, twitch_id="12345", login_name=login)


def build_user_with_tg(**tg_overrides: Any) -> SimpleNamespace:
    user = build_user()
    user.telegram = build_tg(**tg_overrides)
    return user


def build_tg(**overrides: Any) -> SimpleNamespace:
    fields: dict[str, Any] = {
        "clips_chat_id": "-100500",
        "clips_delivery": "link",
        "clips_orientation": "landscape",
        "clips_mode": "all",
        "last_clip_date": None,
        "last_highlight_date": None,
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


def delivery_row(row_id: int, kind: str = "clip", created_at: datetime = NOW) -> SimpleNamespace:
    meta = {"broadcaster_login": "streamer", "broadcaster_name": "Streamer"}
    if kind == "clip":
        meta.update(creator_login="viewer", game_name="Just Chatting", duration=30, video_id="555", vod_offset=None)
    return SimpleNamespace(
        id=row_id,
        kind=kind,
        twitch_id=f"t{row_id}",
        title=f"Заголовок {row_id}",
        creator_name="Viewer" if kind == "clip" else "Streamer",
        url=CLIP_URL if kind == "clip" else "https://www.twitch.tv/videos/9",
        thumbnail_url=None,
        twitch_created_at=created_at,
        meta=meta,
    )


async def _async_value(value: Any) -> Any:
    return value


def _async_dict(value: dict[str, Any]) -> Any:
    async def inner(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return value

    return inner


# ── Клипы: поиск нового и курсор ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_clips_first_run_takes_only_last_minutes_and_writes_cursor(monkeypatch: pytest.MonkeyPatch) -> None:
    """Первый запуск (курсор пуст): окно 6 минут, курсор пишется всегда."""
    session = FakeSession()
    ledger = FakeLedger()
    service = build_service(ledger=ledger, session=session)
    fetched = [clip("fresh", -timedelta(minutes=2)), clip("old", -timedelta(minutes=30))]
    monkeypatch.setattr(service, "_fetch_clips", lambda **_kwargs: _async_value(fetched))

    await service._poll_user_clips("token", build_user(), build_tg(), NOW)

    assert ledger.recorded_ids("clip") == ["fresh"]
    # Курсор — на минуту позади самого нового клипа.
    assert session.cursor_values()["last_clip_date"] == NOW - timedelta(minutes=3)


@pytest.mark.asyncio
async def test_clips_first_run_without_clips_still_writes_cursor(monkeypatch: pytest.MonkeyPatch) -> None:
    """Регрессия TWI-2: раньше при пустом курсоре и без клипов курсор не писался никогда."""
    session = FakeSession()
    ledger = FakeLedger()
    service = build_service(ledger=ledger, session=session)
    monkeypatch.setattr(service, "_fetch_clips", lambda **_kwargs: _async_value([]))

    await service._poll_user_clips("token", build_user(), build_tg(), NOW)

    assert ledger.recorded == []
    assert session.cursor_values()["last_clip_date"] == NOW - _FIRST_RUN_LOOKBACK


@pytest.mark.asyncio
async def test_clips_existing_cursor_moves_to_newest_minus_lag(monkeypatch: pytest.MonkeyPatch) -> None:
    session = FakeSession()
    ledger = FakeLedger()
    service = build_service(ledger=ledger, session=session)
    cursor = NOW - timedelta(hours=1)
    fetched = [clip("c1", -timedelta(minutes=50)), clip("c2", -timedelta(minutes=5))]
    monkeypatch.setattr(service, "_fetch_clips", lambda **_kwargs: _async_value(fetched))

    await service._poll_user_clips("token", build_user(), build_tg(last_clip_date=cursor), NOW)

    assert ledger.recorded_ids("clip") == ["c1", "c2"]
    assert session.cursor_values()["last_clip_date"] == NOW - timedelta(minutes=6)  # c2 (−5 мин) − лаг 60 с


@pytest.mark.asyncio
async def test_clips_cursor_untouched_when_nothing_after_it(monkeypatch: pytest.MonkeyPatch) -> None:
    session = FakeSession()
    ledger = FakeLedger()
    service = build_service(ledger=ledger, session=session)
    cursor = NOW - timedelta(hours=1)
    monkeypatch.setattr(service, "_fetch_clips", lambda **_kwargs: _async_value([clip("old", -timedelta(minutes=90))]))

    await service._poll_user_clips("token", build_user(), build_tg(last_clip_date=cursor), NOW)

    assert ledger.recorded == []
    assert not session.committed
    assert _CURSOR_LAG == timedelta(seconds=60)


@pytest.mark.asyncio
async def test_clip_items_carry_post_data(monkeypatch: pytest.MonkeyPatch) -> None:
    service = build_service()
    metas = {"c1": {"creator_login": "viewer", "game_name": "Just Chatting", "vod_offset": 480}}

    items = service._clip_items(build_user("Streamer"), [clip("c1", -timedelta(minutes=1))], metas)

    assert items[0]["url"] == "https://clips.twitch.tv/c1"
    assert items[0]["creator_name"] == "Viewer"
    assert items[0]["twitch_created_at"] == NOW - timedelta(minutes=1)
    # Логин канала берётся из нашего пользователя, а не из отображаемого имени.
    assert items[0]["meta"]["broadcaster_login"] == "Streamer"
    assert items[0]["meta"]["vod_offset"] == 480


# ── Яркие моменты ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_highlights_dedup_by_published_at(monkeypatch: pytest.MonkeyPatch) -> None:
    """Создан раньше порога, опубликован после — новый (Get Videos сортирует по публикации)."""
    session = FakeSession()
    ledger = FakeLedger()
    service = build_service(ledger=ledger, session=session)
    cursor = NOW - timedelta(hours=2)
    fetched = [
        highlight("222", at(-timedelta(minutes=10))),
        highlight("111", at(-timedelta(minutes=30)), created_at=at(-timedelta(hours=5))),
    ]
    monkeypatch.setattr(service, "_fetch_highlights", lambda **_kwargs: _async_value(fetched))

    await service._poll_user_highlights("token", build_user(), build_tg(last_highlight_date=cursor), NOW)

    # Записываются в порядке выдачи (свежие первыми); порядок доставки задаёт журнал по времени создания.
    assert ledger.recorded_ids("highlight") == ["222", "111"]
    stored = ledger.recorded[0][2][0]
    assert stored["creator_name"] == "Streamer"
    assert stored["meta"]["broadcaster_login"] == "streamer"
    assert stored["meta"]["duration"] == "12m34s"
    # Самый новый по публикации (222, −10 мин) минус лаг.
    assert session.cursor_values()["last_highlight_date"] == NOW - timedelta(minutes=11)


@pytest.mark.asyncio
async def test_highlights_first_run_writes_cursor(monkeypatch: pytest.MonkeyPatch) -> None:
    """Регрессия TWI-2: «первый запуск» повторялся на каждом опросе."""
    session = FakeSession()
    ledger = FakeLedger()
    service = build_service(ledger=ledger, session=session)
    monkeypatch.setattr(service, "_fetch_highlights", lambda **_kwargs: _async_value([]))

    await service._poll_user_highlights("token", build_user(), build_tg(), NOW)

    assert ledger.recorded == []
    assert session.cursor_values()["last_highlight_date"] == NOW - _FIRST_RUN_LOOKBACK


class FakeResponse:
    def __init__(self, page: dict[str, Any]) -> None:
        self._page = page
        self.is_success = True
        self.status_code = 200

    def json(self) -> dict[str, Any]:
        return self._page


class FakeVideosClient:
    """httpx-заглушка: отдаёт страницы Get Videos по порядку, помнит запросы."""

    responses: list[dict[str, Any]] = []

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []

    async def __aenter__(self) -> "FakeVideosClient":
        return self

    async def __aexit__(self, *args: Any) -> bool:
        return False

    async def get(self, url: str, params: dict[str, str] | None = None, **_kwargs: Any) -> FakeResponse:
        self.requests.append({"url": url, "params": dict(params or {})})
        page = type(self).responses.pop(0)
        return FakeResponse(page)


@pytest.mark.asyncio
async def test_fetch_highlights_stops_on_older_item(monkeypatch: pytest.MonkeyPatch) -> None:
    """Пагинация прекращается на первом моменте не новее threshold."""
    threshold = datetime(2026, 10, 20, 12, 0, 0)
    holder: dict[str, FakeVideosClient] = {}

    def make_client() -> FakeVideosClient:
        holder["client"] = FakeVideosClient()
        return holder["client"]

    FakeVideosClient.responses = [
        {
            "data": [
                highlight("222", "2026-10-20T18:00:00.123456789+00:00"),
                highlight("111", "2026-10-20T16:30:00.987654321+00:00"),
                highlight("000", "2026-10-19T10:00:00.000000001+00:00"),  # старее — стоп
            ],
            "pagination": {"cursor": "next"},
        },
    ]
    monkeypatch.setattr("services.clips_poller.twitch_http_client", make_client)
    service = build_service()

    result = await service._fetch_highlights(access_token="token", user_id="12345", threshold=threshold)

    assert [v["id"] for v in result] == ["222", "111"]
    req = holder["client"].requests[0]
    assert req["url"] == "https://api.twitch.tv/helix/videos"
    assert req["params"]["user_id"] == "12345"
    assert req["params"]["type"] == "highlight"


def test_parse_created_at_formats() -> None:
    """Клиповый формат (Z, секунды) и видео-формат (наносекунды) парсятся одинаково."""
    assert service_parse("2026-09-16T02:45:30Z") == datetime(2026, 9, 16, 2, 45, 30)
    assert service_parse("2026-10-20T16:30:00.987654321+00:00") == datetime(2026, 10, 20, 16, 30, 0, 987654)
    assert service_parse("2026-10-20T16:30:00.5Z") == datetime(2026, 10, 20, 16, 30, 0, 500000)
    assert service_parse("мусор") <= datetime.now(UTC).replace(tzinfo=None)


def service_parse(value: str) -> datetime:
    service = object.__new__(ClipsPollerService)
    return service._parse_created_at(value)


# ── Доставка ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_deliver_publishes_with_qos1_and_marks_sent() -> None:
    mqtt = FakeMQTT()
    ledger = FakeLedger()
    ledger.open_rows = [delivery_row(3), delivery_row(4, kind="highlight")]
    service = build_service(mqtt=mqtt, ledger=ledger)

    await service._deliver_pending("token", build_user(), build_tg(), NOW)

    assert [(topic, qos) for topic, _, qos in mqtt.published] == [
        ("telegram/send_message", 1),
        ("telegram/send_message", 1),
    ]
    request = mqtt.published[0][1]
    assert isinstance(request, SendMessageRequest)
    assert request.request_id == "clip:3"
    assert request.chat_id == "-100500"
    assert request.parse_mode == "HTML"
    assert request.idempotent is True
    assert request.message_text.startswith('🎬 <a href="' + CLIP_URL + '">Заголовок 3</a>')
    assert [button.text for button in request.inline_buttons] == ["Клип", "Канал"]
    assert ledger.published_ids == [3, 4]


@pytest.mark.asyncio
async def test_deliver_stops_when_broker_rejects() -> None:
    """Брокер не принял команду — остальные не шлём, строки ждут следующего опроса."""
    mqtt = FakeMQTT(ok=False)
    ledger = FakeLedger()
    ledger.open_rows = [delivery_row(3), delivery_row(4)]
    service = build_service(mqtt=mqtt, ledger=ledger)

    await service._deliver_pending("token", build_user(), build_tg(), NOW)

    assert len(mqtt.published) == 1
    assert ledger.published_ids == []


@pytest.mark.asyncio
async def test_deliver_row_error_does_not_block_next_row(monkeypatch: pytest.MonkeyPatch) -> None:
    mqtt = FakeMQTT()
    ledger = FakeLedger()
    ledger.open_rows = [delivery_row(3), delivery_row(4)]
    service = build_service(mqtt=mqtt, ledger=ledger)
    real = service._deliver_row
    calls: list[int] = []

    async def flaky(*args: Any, **kwargs: Any) -> bool:
        row = args[3]
        calls.append(row.id)
        if row.id == 3:
            raise RuntimeError("boom")
        return await real(*args, **kwargs)

    monkeypatch.setattr(service, "_deliver_row", flaky)

    await service._deliver_pending("token", build_user(), build_tg(), NOW)

    # Исключение на одной строке не роняет пачку: она остаётся в pending, следующая уходит.
    assert calls == [3, 4]
    assert ledger.published_ids == [4]


@pytest.mark.asyncio
async def test_video_mode_uses_orientation(monkeypatch: pytest.MonkeyPatch) -> None:
    mqtt = FakeMQTT()
    ledger = FakeLedger()
    ledger.open_rows = [delivery_row(3)]
    service = build_service(mqtt=mqtt, ledger=ledger)
    monkeypatch.setattr(
        service,
        "_fetch_clip_download_urls",
        lambda *_a, **_k: _async_value({"landscape": "https://v/L.mp4", "portrait": "https://v/P.mp4"}),
    )

    await service._deliver_pending(
        "token", build_user(), build_tg(clips_delivery="video", clips_orientation="portrait"), NOW
    )

    request = mqtt.published[0][1]
    assert mqtt.published[0][0] == "telegram/send_video"
    assert isinstance(request, SendVideoRequest)
    assert request.video_url == "https://v/P.mp4"
    assert request.source_url == CLIP_URL
    assert request.caption.startswith("🎬 ")
    assert request.parse_mode == "HTML"
    assert request.idempotent is True
    assert [button.text for button in request.inline_buttons or []] == ["Клип", "Канал"]


@pytest.mark.asyncio
async def test_video_mode_falls_back_to_landscape_then_thumbnail_then_link(monkeypatch: pytest.MonkeyPatch) -> None:
    service = build_service()
    row = delivery_row(3)
    urls: dict[str, str | None] = {}
    monkeypatch.setattr(service, "_fetch_clip_download_urls", lambda *_a, **_k: _async_value(urls))

    urls.update(landscape="https://v/L.mp4", portrait=None)
    assert await service._resolve_video_url("t", "12345", row, "portrait") == "https://v/L.mp4"
    # Оба отсутствуют — thumbnail_url workaround (всегда альбомный).
    urls.clear()
    row.thumbnail_url = "https://clips-media-assets2.twitch.tv/abc-offset-0-preview-480x272.jpg"
    assert (
        await service._resolve_video_url("t", "12345", row, "portrait")
        == "https://clips-media-assets2.twitch.tv/abc-offset-0.mp4"
    )
    row.thumbnail_url = None
    assert await service._resolve_video_url("t", "12345", row, "landscape") is None


@pytest.mark.asyncio
async def test_video_mode_without_url_goes_as_link(monkeypatch: pytest.MonkeyPatch) -> None:
    mqtt = FakeMQTT()
    ledger = FakeLedger()
    ledger.open_rows = [delivery_row(3)]
    service = build_service(mqtt=mqtt, ledger=ledger)
    monkeypatch.setattr(service, "_fetch_clip_download_urls", lambda *_a, **_k: _async_value({}))

    await service._deliver_pending("token", build_user(), build_tg(clips_delivery="video"), NOW)

    assert [topic for topic, _, _ in mqtt.published] == ["telegram/send_message"]


@pytest.mark.asyncio
async def test_highlights_always_go_as_link(monkeypatch: pytest.MonkeyPatch) -> None:
    mqtt = FakeMQTT()
    ledger = FakeLedger()
    ledger.open_rows = [delivery_row(9, kind="highlight")]
    service = build_service(mqtt=mqtt, ledger=ledger)

    await service._deliver_pending("token", build_user(), build_tg(clips_delivery="video"), NOW)

    request = mqtt.published[0][1]
    assert mqtt.published[0][0] == "telegram/send_message"
    assert request.message_text.startswith("⭐ ")
    assert [button.text for button in request.inline_buttons] == ["Момент", "Канал"]


@pytest.mark.asyncio
async def test_poll_user_runs_all_stages_and_survives_stage_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сбой Twitch на этапе опроса не мешает доставке уже записанных строк."""
    mqtt = FakeMQTT()
    ledger = FakeLedger()
    ledger.open_rows = [delivery_row(5)]
    service = build_service(mqtt=mqtt, ledger=ledger)

    async def get_token(_user: Any) -> str:
        return "token"

    service._token_service = SimpleNamespace(get_valid_access_token=get_token)

    async def broken(**_kwargs: Any) -> list[dict[str, Any]]:
        raise RuntimeError("twitch down")

    monkeypatch.setattr(service, "_fetch_clips", broken)
    monkeypatch.setattr(service, "_poll_user_highlights", broken)

    await service._poll_user(build_user_with_tg())

    assert ledger.published_ids == [5]
    assert [topic for topic, _, _ in mqtt.published] == ["telegram/send_message"]


@pytest.mark.asyncio
async def test_poll_user_skips_user_without_chat() -> None:
    ledger = FakeLedger()
    service = build_service(ledger=ledger)

    await service._poll_user(
        SimpleNamespace(id=7, twitch_id="12345", login_name="s", telegram=build_tg(clips_chat_id=None))
    )

    assert ledger.recorded == []
    assert ledger.expire_calls == []  # срок закрывается один раз за опрос, не на пользователя
    assert ClipDeliveryStatus.PENDING == "pending"


class NoUsersSession(FakeSession):
    """Сессия, у которой подходящих пользователей нет."""

    async def execute(self, stmt: Any) -> SimpleNamespace:
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: []))


@pytest.mark.asyncio
async def test_periodic_poll_expires_overdue_even_without_users() -> None:
    """Срок закрывается всем: пользователь, выключивший клипы, из опроса выпадает,
    но его недоставленные строки не должны вечно висеть «В очереди»."""
    ledger = FakeLedger()
    ledger.expired = 3
    service = build_service(ledger=ledger, session=NoUsersSession())

    await service.run_periodic_poll()

    assert len(ledger.expire_calls) == 1


@pytest.mark.asyncio
async def test_periodic_poll_survives_expiry_error() -> None:
    class BrokenLedger(FakeLedger):
        async def expire_overdue(self, now: datetime) -> int:
            raise RuntimeError("db is down")

    service = build_service(ledger=BrokenLedger(), session=NoUsersSession())

    await service.run_periodic_poll()  # ошибка закрытия сроков не роняет джобу
