# ruff: noqa: S101, S105, S106, S107, ARG001, ARG002, ARG005, PT011, SLF001

"""Юнит-тесты реестра видов трусов (utils/pants.py) и сервиса PantsService."""

from datetime import datetime, timedelta

import pytest
import sqlalchemy as sa

from database.models import Chatter, PantsCurrent, PantsTransfer
from services.pants import PantsService
from tests.unit.fixtures.fake_redis import SessionCtx
from utils.pants import PANTS_ADJ, PANTS_COLORS, PANTS_NOUNS, PantsStyle, pants_count, random_style


class TestRegistry:
    def test_title_nominative_and_genitive(self):
        style = PantsStyle(color=1, adj=1, noun=1)  # красные кружевные трусы
        assert style.title() == "красные кружевные трусы"
        assert style.title(genitive=True) == "красных кружевных трусов"

    def test_title_fancy_noun(self):
        style = PantsStyle(color=2, adj=5, noun=4)  # чёрные в горошек стринги
        assert style.title() == "чёрные в горошек стринги"
        assert style.title(genitive=True) == "чёрных в горошек стрингов"

    def test_immutable_adj_forms_coincide(self):
        style = PantsStyle(color=3, adj=14, noun=1)  # белые с дыркой трусы
        assert style.title() == "белые с дыркой трусы"
        assert style.title(genitive=True) == "белых с дыркой трусов"

    def test_random_style_respects_exclude(self):
        current = PantsStyle(color=1, adj=1, noun=1)
        for _ in range(50):
            assert random_style(current) != current

    def test_codes_are_stable_dicts(self):
        """Коды — стабильные ключи dict (в БД пишутся int, порядок только append)."""
        assert PANTS_COLORS[1] == ("красные", "красных")
        assert PANTS_ADJ[1] == ("кружевные", "кружевных")
        assert PANTS_NOUNS[1] == ("трусы", "трусов")
        assert len(PANTS_COLORS) == 14
        assert len(PANTS_ADJ) == 15
        assert len(PANTS_NOUNS) == 4

    def test_random_style_codes_within_dicts(self):
        for _ in range(100):
            style = random_style()
            assert style.color in PANTS_COLORS
            assert style.adj in PANTS_ADJ
            assert style.noun in PANTS_NOUNS

    @pytest.mark.parametrize(
        ("count", "expected"),
        [
            (1, "1 трусы"),
            (21, "21 трусы"),
            (101, "101 трусы"),
            (2, "2 трусов"),
            (5, "5 трусов"),
            (11, "11 трусов"),
            (14, "14 трусов"),
            (22, "22 трусов"),
            (100, "100 трусов"),
        ],
    )
    def test_pants_count(self, count, expected):
        """«Трусы» — только для 1 (и 21, 31…), иначе «трусов»."""
        assert pants_count(count) == expected


@pytest.fixture
def service(db_session) -> PantsService:
    return PantsService(lambda: SessionCtx(db_session))


async def add_chatter(db_session, twitch_id: int, login: str, name: str) -> None:
    db_session.add(Chatter(twitch_id=twitch_id, login=login, display_name=name))
    await db_session.flush()


class TestCurrentStyle:
    async def test_creates_first_style(self, service, db_session):
        await add_chatter(db_session, 1, "alice", "Alice")

        style = await service.get_or_create_current(1, "alice", "Alice")

        assert style is not None
        row = (await db_session.execute(sa.select(PantsCurrent))).scalar_one()
        assert (row.color, row.adj, row.noun) == (style.color, style.adj, style.noun)

    async def test_upserts_chatter_identity(self, service, db_session):
        """Логин/имя чаттера обновляются при повторной записи (Twitch-ники меняются)."""
        await service.get_or_create_current(1, "alice", "Alice")
        await service.get_or_create_current(1, "alice_new", "AliceNew")

        row = (await db_session.execute(sa.select(Chatter))).scalar_one()
        assert row.twitch_id == 1
        assert row.login == "alice_new"
        assert row.display_name == "AliceNew"

    async def test_returns_existing_without_reset(self, service, db_session):
        await add_chatter(db_session, 1, "alice", "Alice")
        first = await service.get_or_create_current(1, "alice", "Alice")

        second = await service.get_or_create_current(1, "alice", "Alice")

        assert first == second  # свежесозданная пара не перегенерируется

    async def test_weekly_auto_reset(self, service, db_session):
        """Пара старше 7 дней тихо перегенерируется при следующем чтении."""
        await add_chatter(db_session, 1, "alice", "Alice")
        old = await service.get_or_create_current(1, "alice", "Alice")
        await db_session.execute(
            sa.update(PantsCurrent)
            .where(PantsCurrent.chatter_id == 1)
            .values(updated_at=datetime.utcnow() - timedelta(days=8))
        )
        await db_session.flush()

        fresh = await service.get_or_create_current(1, "alice", "Alice")

        assert fresh is not None
        assert fresh != old

    async def test_change_style_new_differs(self, service, db_session):
        await add_chatter(db_session, 1, "alice", "Alice")
        old = await service.get_or_create_current(1, "alice", "Alice")

        old_back, new = await service.change_style(1, "alice", "Alice")

        assert old_back == old
        assert new != old
        row = (await db_session.execute(sa.select(PantsCurrent))).scalar_one()
        assert (row.color, row.adj, row.noun) == (new.color, new.adj, new.noun)

    async def test_change_style_first_ever(self, service, db_session):
        await add_chatter(db_session, 1, "alice", "Alice")

        old, new = await service.change_style(1, "alice", "Alice")

        assert old is None
        assert new is not None


class TestTransfersAndQueries:
    @staticmethod
    async def seed(db_session, service: PantsService) -> None:
        await add_chatter(db_session, 1, "alice", "Alice")
        await add_chatter(db_session, 2, "bob", "Bob")
        await add_chatter(db_session, 3, "carol", "Carol")
        style = PantsStyle(color=1, adj=1, noun=1)
        # Alice дважды забрала у Bob, Bob забрал у Alice, Carol выиграла свои
        await service.record_win(10, (2, "bob", "Bob"), (1, "alice", "Alice"), style, 3)
        await service.record_win(10, (2, "bob", "Bob"), (1, "alice", "Alice"), style, 4)
        await service.record_win(10, (1, "alice", "Alice"), (2, "bob", "Bob"), style, 2)
        await service.record_win(11, (3, "carol", "Carol"), (3, "carol", "Carol"), style, 5)

    async def test_my_summary(self, service, db_session):
        await self.seed(db_session, service)

        summary = await service.my_summary(10, 1)

        assert summary is not None
        assert summary.total == 2
        assert not summary.last_is_self
        assert summary.last_target_display_name == "Bob"

    async def test_my_summary_self_kept(self, service, db_session):
        await self.seed(db_session, service)

        summary = await service.my_summary(11, 3)

        assert summary is not None
        assert summary.total == 1
        assert summary.last_is_self

    async def test_top_stolen_excludes_self_wins(self, service, db_session):
        await self.seed(db_session, service)

        top = await service.top(kind="stolen", channel_id=10, limit=10)

        # Alice (2) и Bob (1); Carol со self-win на канале 10 не участвует
        assert [(e.display_name, e.count) for e in top] == [("Alice", 2), ("Bob", 1)]

    async def test_top_lost(self, service, db_session):
        await self.seed(db_session, service)

        top = await service.top(kind="lost", channel_id=10, limit=10)

        assert [(e.display_name, e.count) for e in top] == [("Bob", 2), ("Alice", 1)]

    async def test_totals(self, service, db_session):
        await self.seed(db_session, service)

        assert await service.total() == 4
        assert await service.total(channel_id=10) == 3
        assert await service.total(channel_id=11) == 1

    async def test_record_win_ensures_target_chatter(self, service, db_session):
        """БД лежала при старте (target не записан) и ожила к финалу: передача
        не теряется по FK — record_win сам upsert'ит обоих чаттеров."""
        await service.record_win(10, (9, "ghost", "Ghost"), (7, "alice", "Alice"), PantsStyle(1, 1, 1), 3)

        chatters = (await db_session.execute(sa.select(Chatter))).scalars().all()
        assert {c.twitch_id for c in chatters} == {9, 7}
        transfers = (await db_session.execute(sa.select(PantsTransfer))).scalars().all()
        assert len(transfers) == 1
        assert transfers[0].target_chatter_id == 9

    async def test_recent_joins_chatters(self, service, db_session):
        await self.seed(db_session, service)

        items = await service.recent(channel_id=10, limit=10)

        assert len(items) == 3
        assert items[0].winner_login == "bob"
        assert items[0].target_login == "alice"
        assert items[0].style.title() == "красные кружевные трусы"

    async def test_channels_stats_sorted_by_month(self, service, db_session):
        await self.seed(db_session, service)
        # Канал 11: переносим его запись в прошлое — месяц пустеет
        await db_session.execute(
            sa.update(PantsTransfer)
            .where(PantsTransfer.channel_id == 11)
            .values(created_at=datetime.utcnow() - timedelta(days=40))
        )
        await db_session.flush()

        stats = await service.channels_stats()

        # Канал 10 свежее (3 за месяц) — выше канала 11 (всего 1, за месяц 0)
        assert [(s.channel_id, s.total, s.last_30d) for s in stats] == [(10, 3, 3), (11, 1, 0)]

    async def test_me_top_channels(self, service, db_session):
        await self.seed(db_session, service)

        won = await service.me_top_channels(chatter_twitch_id=1, side="won")
        lost = await service.me_top_channels(chatter_twitch_id=2, side="lost")

        assert won == [(10, 2)]
        assert lost == [(10, 2)]

    async def test_me_self_wins(self, service, db_session):
        await self.seed(db_session, service)

        assert await service.me_self_wins(chatter_twitch_id=3) == 1
        assert await service.me_self_wins(chatter_twitch_id=1) == 0
