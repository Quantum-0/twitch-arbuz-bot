"""Юнит-тесты журнала доставок клипов (services/clips_ledger.py) на реальном PostgreSQL."""

from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from database.models import ClipDelivery, User
from services.clips_ledger import (
    EXPIRED_ERROR,
    MAX_DELIVERIES_PER_POLL,
    ClipsLedgerService,
    delivery_id_from_request_id,
    request_id_for,
    retry_delay,
)

NOW = datetime(2026, 12, 17, 12, 0, 0)


class SessionCtx:
    """Прокси: сервис открывает сессию через ``async with factory()``, тест живёт в savepoint."""

    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, *args):
        return False


def item(twitch_id: str, created_at: datetime, title: str = "Клип") -> dict:
    return {
        "twitch_id": twitch_id,
        "title": title,
        "creator_name": "Viewer",
        "url": f"https://clips.twitch.tv/{twitch_id}",
        "thumbnail_url": None,
        "twitch_created_at": created_at,
        "meta": {"broadcaster_login": "streamer"},
    }


async def rows(db_session, user_id: int) -> list[ClipDelivery]:
    # Сервис делает Core-UPDATE без синхронизации identity map (в проде каждая
    # операция идёт в своей сессии) — в тесте сбрасываем кэш объектов сессии.
    db_session.expire_all()
    stmt = select(ClipDelivery).where(ClipDelivery.user_id == user_id).order_by(ClipDelivery.id)
    return list((await db_session.execute(stmt)).scalars().all())


async def add_row(db_session, user_id: int, **overrides) -> ClipDelivery:
    values = {
        "user_id": user_id,
        "kind": "clip",
        "twitch_id": "c1",
        "title": "Клип",
        "url": "https://clips.twitch.tv/c1",
        "twitch_created_at": NOW,
    }
    values.update(overrides)
    row = ClipDelivery(**values)
    db_session.add(row)
    await db_session.commit()
    await db_session.refresh(row)
    return row


@pytest.fixture
def ledger(db_session) -> ClipsLedgerService:
    return ClipsLedgerService(lambda: SessionCtx(db_session))


def test_request_id_roundtrip() -> None:
    assert request_id_for(42) == "clip:42"
    assert delivery_id_from_request_id("clip:42") == 42
    assert delivery_id_from_request_id("stream_online:1") is None
    assert delivery_id_from_request_id("clip:abc") is None


def test_retry_delay_schedule() -> None:
    delays = [retry_delay(n) for n in range(1, 8)]
    assert delays == [
        timedelta(minutes=5),
        timedelta(minutes=15),
        timedelta(hours=1),
        timedelta(hours=3),
        timedelta(hours=6),
        timedelta(hours=12),
        timedelta(hours=12),
    ]
    # Попыток ещё не было (гонка: результат пришёл раньше отметки о публикации) — как одна.
    assert retry_delay(0) == timedelta(minutes=5)


class TestRecord:
    async def test_creates_rows_and_ignores_duplicates(self, ledger, db_session, test_user) -> None:
        items = [item("c1", NOW), item("c2", NOW + timedelta(minutes=1))]

        assert await ledger.record(test_user.id, "clip", items) == 2
        # Повторная запись тех же клипов (перепубликация, повторный опрос) — 0 новых.
        assert await ledger.record(test_user.id, "clip", items) == 0
        # Тот же twitch_id другого вида — отдельная строка.
        assert await ledger.record(test_user.id, "highlight", items[:1]) == 1

        stored = await rows(db_session, test_user.id)
        assert [(row.kind, row.twitch_id, row.status, row.attempts) for row in stored] == [
            ("clip", "c1", "pending", 0),
            ("clip", "c2", "pending", 0),
            ("highlight", "c1", "pending", 0),
        ]
        assert stored[0].meta == {"broadcaster_login": "streamer"}

    async def test_empty_input_is_noop(self, ledger) -> None:
        assert await ledger.record(1, "clip", []) == 0


class TestDue:
    async def test_selection_rules(self, ledger, db_session, test_user) -> None:
        await add_row(db_session, test_user.id, twitch_id="fresh")
        waiting = await add_row(
            db_session, test_user.id, twitch_id="waiting", next_attempt_at=NOW + timedelta(minutes=5)
        )
        await add_row(db_session, test_user.id, twitch_id="retry", next_attempt_at=NOW - timedelta(seconds=1))
        await add_row(
            db_session,
            test_user.id,
            twitch_id="stale",
            status="sent",
            last_attempt_at=NOW - timedelta(minutes=31),
        )
        recent_sent = await add_row(
            db_session,
            test_user.id,
            twitch_id="recent",
            status="sent",
            last_attempt_at=NOW - timedelta(minutes=1),
        )
        done = await add_row(db_session, test_user.id, twitch_id="done", status="success")

        due = await ledger.due(test_user.id, NOW)

        assert [row.twitch_id for row in due] == ["fresh", "retry", "stale"]
        assert {row.id for row in due}.isdisjoint({waiting.id, recent_sent.id, done.id})

    async def test_order_and_limit(self, ledger, db_session, test_user) -> None:
        for index in range(MAX_DELIVERIES_PER_POLL + 5):
            await add_row(
                db_session, test_user.id, twitch_id=f"c{index:02d}", twitch_created_at=NOW - timedelta(minutes=index)
            )
        await db_session.commit()

        due = await ledger.due(test_user.id, NOW)

        assert len(due) == MAX_DELIVERIES_PER_POLL
        # Старые клипы уходят первыми.
        assert [row.twitch_id for row in due[:2]] == ["c24", "c23"]


class TestMarkPublished:
    async def test_pending_becomes_sent(self, ledger, db_session, test_user) -> None:
        row = await add_row(db_session, test_user.id, next_attempt_at=NOW - timedelta(seconds=1))

        await ledger.mark_published(row.id, NOW)

        stored = (await rows(db_session, test_user.id))[0]
        assert (stored.status, stored.attempts, stored.last_attempt_at, stored.next_attempt_at) == (
            "sent",
            1,
            NOW,
            None,
        )

    async def test_does_not_override_success(self, ledger, db_session, test_user) -> None:
        """Результат может прийти раньше, чем поллер запишет публикацию."""
        row = await add_row(db_session, test_user.id, status="success", message_id="5")

        await ledger.mark_published(row.id, NOW)

        stored = (await rows(db_session, test_user.id))[0]
        assert (stored.status, stored.attempts) == ("success", 0)

    async def test_keeps_pause_assigned_by_failure(self, ledger, db_session, test_user) -> None:
        """Гонка: результат-неудача назначил паузу раньше отметки о публикации."""
        row = await add_row(db_session, test_user.id, next_attempt_at=NOW + timedelta(minutes=5))

        await ledger.mark_published(row.id, NOW)

        stored = (await rows(db_session, test_user.id))[0]
        assert (stored.status, stored.attempts, stored.next_attempt_at) == ("pending", 1, NOW + timedelta(minutes=5))


class TestApplyResult:
    async def test_success(self, ledger, db_session, test_user) -> None:
        row = await add_row(db_session, test_user.id, status="sent", attempts=1)

        assert await ledger.apply_result(
            request_id_for(row.id),
            success=True,
            message_id="77",
            message_link="https://t.me/mychannel/77",
            error=None,
            now=NOW,
        )

        stored = (await rows(db_session, test_user.id))[0]
        assert (stored.status, stored.message_id, stored.message_link, stored.uploaded_at) == (
            "success",
            "77",
            "https://t.me/mychannel/77",
            NOW,
        )

    async def test_failure_schedules_retry(self, ledger, db_session, test_user) -> None:
        row = await add_row(db_session, test_user.id, status="sent", attempts=1)

        await ledger.apply_result(
            request_id_for(row.id), success=False, message_id=None, message_link=None, error="Bot kicked", now=NOW
        )

        stored = (await rows(db_session, test_user.id))[0]
        # Первая попытка не удалась — повтор через 5 минут.
        assert (stored.status, stored.error, stored.next_attempt_at) == (
            "pending",
            "Bot kicked",
            NOW + timedelta(minutes=5),
        )

    async def test_failure_after_deadline_is_final(self, ledger, db_session, test_user) -> None:
        row = await add_row(db_session, test_user.id, status="sent", attempts=1, created_at=NOW - timedelta(days=8))

        await ledger.apply_result(
            request_id_for(row.id), success=False, message_id=None, message_link=None, error="down", now=NOW
        )

        stored = (await rows(db_session, test_user.id))[0]
        assert (stored.status, stored.error) == ("failed", "down")

    async def test_late_success_wins_over_failed(self, ledger, db_session, test_user) -> None:
        row = await add_row(db_session, test_user.id, status="failed", error="Истёк срок", attempts=9)

        await ledger.apply_result(
            request_id_for(row.id), success=True, message_id="3", message_link=None, error=None, now=NOW
        )

        stored = (await rows(db_session, test_user.id))[0]
        assert (stored.status, stored.error, stored.message_id) == ("success", None, "3")

    async def test_duplicate_success_is_idempotent(self, ledger, db_session, test_user) -> None:
        row = await add_row(db_session, test_user.id, status="success", message_id="5", uploaded_at=NOW)

        await ledger.apply_result(
            request_id_for(row.id),
            success=True,
            message_id="5",
            message_link=None,
            error=None,
            now=NOW + timedelta(hours=1),
        )

        stored = (await rows(db_session, test_user.id))[0]
        assert stored.uploaded_at == NOW

    async def test_foreign_request_id_ignored(self, ledger) -> None:
        assert not await ledger.apply_result(
            "stream_online:1", success=True, message_id="1", message_link=None, error=None, now=NOW
        )


class TestExpireOverdue:
    async def test_closes_only_old_open_rows_of_any_user(self, ledger, db_session, test_user) -> None:
        await add_row(db_session, test_user.id, twitch_id="old", created_at=NOW - timedelta(days=8))
        await add_row(db_session, test_user.id, twitch_id="old_sent", status="sent", created_at=NOW - timedelta(days=8))
        await add_row(db_session, test_user.id, twitch_id="fresh")
        await add_row(
            db_session, test_user.id, twitch_id="old_success", status="success", created_at=NOW - timedelta(days=8)
        )
        # Пользователь, которого поллер не опрашивает (выключил клипы): его срок тоже закрывается.
        other = User(
            twitch_id="999999",
            login_name="other_streamer",
            profile_image_url="https://example.com/o.png",
            access_token="t",
            refresh_token="t",
        )
        db_session.add(other)
        await db_session.commit()
        other_id = other.id  # rows() сбрасывает кэш сессии — id запоминаем заранее
        await add_row(db_session, other_id, twitch_id="foreign_old", created_at=NOW - timedelta(days=8))
        await add_row(db_session, other_id, twitch_id="foreign_fresh")

        assert await ledger.expire_overdue(NOW) == 3

        stored = {row.twitch_id: row for row in await rows(db_session, test_user.id)}
        assert (stored["old"].status, stored["old"].error, stored["old"].next_attempt_at) == (
            "failed",
            EXPIRED_ERROR,
            None,
        )
        assert stored["old_sent"].status == "failed"
        assert stored["fresh"].status == "pending"
        assert stored["old_success"].status == "success"
        assert len(stored) == 4

        foreign = {row.twitch_id: row for row in await rows(db_session, other_id)}
        assert (foreign["foreign_old"].status, foreign["foreign_old"].error) == ("failed", EXPIRED_ERROR)
        assert foreign["foreign_fresh"].status == "pending"
