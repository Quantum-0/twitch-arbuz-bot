# ruff: noqa: S101, S105, S106, S107, ARG001, ARG002, ARG005, PT011, SLF001

"""Юнит-тесты реестра видов трусов (utils/pants.py) и сервиса PantsService."""

from datetime import datetime, timedelta

import pytest
import sqlalchemy as sa

from database.models import Chatter, PantsCurrent, PantsTransfer, User
from services.pants import CollectionStats, PantsService, fetch_sitemap_pages
from tests.unit.fixtures.fake_redis import SessionCtx
from utils.pants import PANTS_ADJ, PANTS_COLORS, PANTS_NOUNS, PantsStyle, random_style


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

    def test_registry_has_pink_and_lace(self):
        """Розовый цвет и «кружевные» есть в реестре — вид «розовые кружевные трусы» собирается."""
        assert any(nominative == "розовые" for nominative, _ in PANTS_COLORS.values())
        assert any(nominative == "кружевные" for nominative, _ in PANTS_ADJ.values())
        assert PantsStyle(color=4, adj=1, noun=1).title() == "розовые кружевные трусы"

    def test_random_style_codes_within_dicts(self):
        for _ in range(100):
            style = random_style()
            assert style.color in PANTS_COLORS
            assert style.adj in PANTS_ADJ
            assert style.noun in PANTS_NOUNS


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
        # Две передачи, но вид один и жертва одна
        assert (summary.unique_kinds, summary.unique_targets) == (1, 1)

    async def test_my_summary_self_kept(self, service, db_session):
        await self.seed(db_session, service)

        summary = await service.my_summary(11, 3)

        assert summary is not None
        assert summary.total == 1
        assert summary.last_is_self
        # Self-win — тоже зритель
        assert (summary.unique_kinds, summary.unique_targets) == (1, 1)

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


async def space_out_created_at(db_session) -> None:
    """В тесте все строки живут в одной транзакции: server-default ``now()`` даёт им
    одно и то же время. Расставляем ``created_at`` по порядку вставки (id), как если
    бы каждая передача коммитилась отдельно, как в проде."""
    await db_session.execute(
        sa.text(
            "UPDATE pants_transfers SET created_at = (now() at time zone 'utc') - interval '1 hour' + interval '1 minute' * id"
        )
    )
    await db_session.flush()


ALICE = (1, "alice", "Alice")
BOB = (2, "bob", "Bob")
CAROL = (3, "carol", "Carol")
DAVE = (4, "dave", "Dave")


class TestCurrentAndThieves:
    """``my_current`` (ответ !моитрусы): текущая пара + последние, кто её таскал."""

    @staticmethod
    async def seed(service: PantsService, db_session) -> PantsStyle:
        pair = PantsStyle(color=1, adj=1, noun=1)
        other = PantsStyle(color=2, adj=2, noun=2)
        # Пару Alice по очереди таскали Carol, Dave, Eve, а затем Bob — свежее всех
        await service.record_win(10, ALICE, BOB, pair, 3)
        await service.record_win(10, ALICE, CAROL, pair, 3)
        await service.record_win(10, ALICE, (4, "dave", "Dave"), pair, 3)
        await service.record_win(10, ALICE, (5, "eve", "Eve"), pair, 3)
        await service.record_win(11, ALICE, BOB, pair, 3)
        # Другую пару Alice стащил Frank — для «розыгрыша этой пары» он не вор
        await service.record_win(10, ALICE, (6, "frank", "Frank"), other, 3)
        # Alice выиграла собственную пару — тоже не вор
        await service.record_win(10, ALICE, ALICE, pair, 3)
        await space_out_created_at(db_session)
        return pair

    async def test_lists_last_thieves_of_the_pair(self, service, db_session, monkeypatch):
        pair = await self.seed(service, db_session)
        monkeypatch.setattr("services.pants.random_style", lambda exclude=None: pair)

        info = await service.my_current(*ALICE)

        assert info is not None
        assert info.style == pair
        # Новые первыми, без повторов (Bob таскал дважды), не более трёх: Carol не влезла
        assert info.thieves == ["Bob", "Eve", "Dave"]

    async def test_never_stolen_pair_has_no_thieves(self, service, db_session, monkeypatch):
        pair = await self.seed(service, db_session)
        monkeypatch.setattr("services.pants.random_style", lambda exclude=None: pair)

        info = await service.my_current(6, "frank", "Frank")

        assert info is not None
        assert info.style == pair
        assert info.thieves == []

    async def test_creates_pair_on_first_call(self, service, db_session, monkeypatch):
        """Пары ещё не было — генерируется (как при первом розыгрыше)."""
        monkeypatch.setattr("services.pants.random_style", lambda exclude=None: PantsStyle(4, 1, 1))

        info = await service.my_current(*ALICE)

        assert info is not None
        assert info.style == PantsStyle(4, 1, 1)
        assert (await db_session.execute(sa.select(PantsCurrent))).scalar_one().chatter_id == ALICE[0]

    async def test_stale_pair_is_reset_and_thieves_follow_new_pair(self, service, db_session, monkeypatch):
        """Пара старше недели перегенерируется; воры ищутся уже по новому виду."""
        pair = await self.seed(service, db_session)
        monkeypatch.setattr("services.pants.random_style", lambda exclude=None: pair)
        await service.my_current(*ALICE)
        await db_session.execute(
            sa.update(PantsCurrent)
            .where(PantsCurrent.chatter_id == ALICE[0])
            .values(updated_at=datetime.utcnow() - timedelta(days=8))
        )
        await db_session.flush()
        fresh = PantsStyle(color=9, adj=13, noun=2)
        monkeypatch.setattr("services.pants.random_style", lambda exclude=None: fresh)

        info = await service.my_current(*ALICE)

        assert info is not None
        assert info.style == fresh
        assert info.thieves == []

    async def test_db_failure_returns_none(self):
        def broken_factory():
            raise RuntimeError("db down")

        assert await PantsService(broken_factory).my_current(*ALICE) is None


class TestCollectionSummary:
    """``my_summary`` (!коллекциятрусов) и ``collection_stats`` (числа над сеткой коллекции)."""

    @staticmethod
    async def seed(service: PantsService, db_session) -> None:
        red = PantsStyle(color=1, adj=1, noun=1)
        blue = PantsStyle(color=2, adj=2, noun=2)
        green = PantsStyle(color=3, adj=3, noun=3)
        # Канал 10: Alice стащила у Bob дважды (один вид), у Carol — раз, оставила свои
        await service.record_win(10, BOB, ALICE, red, 3)
        await service.record_win(10, BOB, ALICE, red, 3)
        await service.record_win(10, CAROL, ALICE, blue, 3)
        await service.record_win(10, ALICE, ALICE, green, 3)
        # Канал Dave (id 4): Alice стащила трусы стримера у него же на стриме
        await service.record_win(DAVE[0], DAVE, ALICE, red, 3)
        # Своё канал (id 1): Alice оставила свои — target == channel
        await service.record_win(1, ALICE, ALICE, red, 3)
        # Чужие передачи Alice не считаются
        await service.record_win(10, ALICE, BOB, blue, 3)
        await space_out_created_at(db_session)

    async def test_my_summary_counts_unique_kinds_and_targets(self, service, db_session):
        """Только этот канал; self-win входит и в виды, и в зрителей; последняя — свои."""
        await self.seed(service, db_session)

        summary = await service.my_summary(10, ALICE[0])

        assert summary is not None
        assert summary.total == 4
        assert (summary.unique_kinds, summary.unique_targets) == (3, 3)
        assert summary.last_is_self
        assert summary.last_style == PantsStyle(3, 3, 3)

    async def test_my_summary_streamer_victim(self, service, db_session):
        await self.seed(service, db_session)

        summary = await service.my_summary(DAVE[0], ALICE[0])

        assert summary is not None
        assert (summary.total, summary.unique_kinds, summary.unique_targets) == (1, 1, 1)
        assert not summary.last_is_self
        assert summary.last_target_display_name == "Dave"

    async def test_my_summary_empty(self, service, db_session):
        await self.seed(service, db_session)

        summary = await service.my_summary(10, DAVE[0])

        assert summary is not None
        assert (summary.total, summary.unique_kinds, summary.unique_targets) == (0, 0, 0)

    async def test_collection_stats_all_channels(self, service, db_session):
        """По всем каналам: 4 уникальных зрителя (включая себя), 2 — стримеры на своих каналах."""
        await self.seed(service, db_session)

        stats = await service.collection_stats(ALICE[0])

        assert (stats.unique_targets, stats.streamers_pants) == (4, 2)

    async def test_collection_stats_empty(self, service, db_session):
        await self.seed(service, db_session)

        assert await service.collection_stats(DAVE[0]) == CollectionStats(unique_targets=0, streamers_pants=0)


class TestCollection:
    """Коллекция чаттера и личные топы каналов (страница /pants/collection/<чаттер>)."""

    @staticmethod
    async def seed(service: PantsService, db_session) -> None:
        red = PantsStyle(color=1, adj=1, noun=1)
        blue = PantsStyle(color=2, adj=2, noun=2)
        green = PantsStyle(color=3, adj=3, noun=3)
        # Alice стащила: канал 10 — 2 пары, канал 11 — 1, канал 12 — 1
        await service.record_win(10, BOB, ALICE, red, 3)
        await service.record_win(11, CAROL, ALICE, red, 3)
        await service.record_win(10, BOB, ALICE, blue, 3)
        await service.record_win(12, CAROL, ALICE, green, 3)
        # Alice выиграла собственные на канале 11
        await service.record_win(11, ALICE, ALICE, red, 3)
        # У Alice таскали: канал 20 — 2 раза, канал 21 — 1 раз (это не её кражи)
        await service.record_win(20, ALICE, BOB, green, 3)
        await service.record_win(20, ALICE, CAROL, green, 3)
        await service.record_win(21, ALICE, BOB, green, 3)
        # Dave выиграл только собственные трусы
        await service.record_win(30, DAVE, DAVE, green, 3)
        await space_out_created_at(db_session)

    async def test_total_and_kinds_include_self_win(self, service, db_session):
        await self.seed(service, db_session)

        total, kinds = await service.collection(ALICE[0])

        assert total == 5
        assert [(kind.style, kind.count) for kind in kinds] == [
            (PantsStyle(1, 1, 1), 3),
            (PantsStyle(2, 2, 2), 1),
            (PantsStyle(3, 3, 3), 1),
        ]

    async def test_empty_collection(self, service, db_session):
        assert await service.collection(99) == (0, [])

    async def test_won_channels_tie_broken_by_last_transfer(self, service, db_session):
        await self.seed(service, db_session)

        ranks = await service.collection_channels(ALICE[0])

        # Каналы 11 и 12 по одной паре: выше тот, где последняя передача свежее (12)
        assert [(rank.channel_id, rank.count) for rank in ranks] == [(10, 2), (12, 1), (11, 1)]
        assert all(isinstance(rank.last_at, datetime) for rank in ranks)

        # Делаем последнюю передачу на канале 11 свежее — он поднимается
        await db_session.execute(
            sa.update(PantsTransfer)
            .where(PantsTransfer.channel_id == 11)
            .values(created_at=datetime.utcnow() + timedelta(days=1))
        )
        await db_session.flush()

        ranks = await service.collection_channels(ALICE[0])
        assert [(rank.channel_id, rank.count) for rank in ranks] == [(10, 2), (11, 1), (12, 1)]

    async def test_only_self_wins_have_no_channels(self, service, db_session):
        """Самовыигрыш — пара в коллекции, но не кража: в топах каналов её нет."""
        await self.seed(service, db_session)

        assert await service.collection_channels(DAVE[0]) == []
        assert (await service.collection(DAVE[0]))[0] == 1

    async def test_channels_limit(self, service, db_session):
        await self.seed(service, db_session)

        ranks = await service.collection_channels(ALICE[0], limit=1)

        assert [(rank.channel_id, rank.count) for rank in ranks] == [(10, 2)]


class TestTopCollectors:
    """«Лучшие коллекционеры»: число уникальных видов, при равенстве — случайный порядок."""

    @staticmethod
    async def seed(service: PantsService) -> list[PantsStyle]:
        kinds = [PantsStyle(color=c, adj=1, noun=1) for c in (1, 2, 3, 4, 5)]
        # Alice — 3 вида (5 выигрышей), Bob — 2, Carol — 2 (5 выигрышей), Dave — 1
        for style in (kinds[0], kinds[0], kinds[1], kinds[2], kinds[2]):
            await service.record_win(10, BOB, ALICE, style, 3)
        for style in (kinds[3], kinds[4]):
            await service.record_win(10, ALICE, BOB, style, 3)
        for style in (kinds[0], kinds[0], kinds[1], kinds[1], kinds[1]):
            await service.record_win(10, ALICE, CAROL, style, 3)
        await service.record_win(10, ALICE, DAVE, kinds[0], 3)
        return kinds

    async def test_sorted_by_unique_kinds_not_wins(self, service, db_session):
        """Carol выигрывала столько же, сколько Alice, но видов у неё меньше."""
        await self.seed(service)

        entries = await service.top_collectors(limit=4)

        assert [(e.login, e.unique_kinds) for e in entries[:1]] == [("alice", 3)]
        assert [(e.login, e.unique_kinds) for e in entries[3:]] == [("dave", 1)]
        tied = entries[1:3]
        assert {e.login for e in tied} == {"bob", "carol"}
        assert [e.unique_kinds for e in tied] == [2, 2]

    async def test_ties_are_randomized(self, service, db_session):
        await self.seed(service)

        second = {(await service.top_collectors(limit=3))[1].login for _ in range(30)}

        # Bob и Carol при равенстве встречаются на втором месте в обоих порядках
        assert second == {"bob", "carol"}

    async def test_self_win_counts_as_kind(self, service, db_session):
        kinds = await self.seed(service)
        await service.record_win(10, DAVE, DAVE, kinds[1], 3)

        entries = {e.login: e.unique_kinds for e in await service.top_collectors()}

        assert entries["dave"] == 2

    async def test_limit_and_empty(self, service, db_session):
        assert await service.top_collectors() == []

        await self.seed(service)

        assert len(await service.top_collectors(limit=2)) == 2


class TestCollectionTargets:
    """«У кого чаще всего таскал» — топ жертв чаттера (правая таблица страницы коллекции)."""

    @staticmethod
    async def seed(service: PantsService, db_session) -> None:
        red = PantsStyle(color=1, adj=1, noun=1)
        blue = PantsStyle(color=2, adj=2, noun=2)
        # Alice таскала: у Bob — 2 раза, у Carol — 2 раза, у Dave — 1 раз
        await service.record_win(10, BOB, ALICE, red, 3)
        await service.record_win(11, BOB, ALICE, red, 3)
        await service.record_win(10, CAROL, ALICE, blue, 3)
        await service.record_win(12, CAROL, ALICE, blue, 3)
        await service.record_win(11, DAVE, ALICE, blue, 3)
        # Свои трусы — не жертва
        await service.record_win(10, ALICE, ALICE, red, 3)
        await space_out_created_at(db_session)

    async def test_sorted_by_count_then_last_transfer(self, service, db_session):
        await self.seed(service, db_session)

        ranks = await service.collection_targets(ALICE[0])

        # Bob и Carol по 2 кражи: выше тот, у кого последняя кража свежее (Carol)
        assert [(rank.login, rank.count) for rank in ranks] == [("carol", 2), ("bob", 2), ("dave", 1)]
        assert ranks[0].twitch_id == CAROL[0]
        assert ranks[0].display_name == "Carol"
        assert all(isinstance(rank.last_at, datetime) for rank in ranks)
        assert ranks[0].last_at > ranks[1].last_at

        # Последняя кража у Bob становится свежее — он поднимается
        await db_session.execute(
            sa.update(PantsTransfer)
            .where(PantsTransfer.target_chatter_id == BOB[0])
            .values(created_at=datetime.utcnow() + timedelta(days=1))
        )
        await db_session.flush()

        ranks = await service.collection_targets(ALICE[0])
        assert [(rank.login, rank.count) for rank in ranks] == [("bob", 2), ("carol", 2), ("dave", 1)]

    async def test_limit_and_empty(self, service, db_session):
        await self.seed(service, db_session)

        # Dave ничего не таскал — пусто
        assert await service.collection_targets(DAVE[0]) == []
        assert [(rank.login, rank.count) for rank in await service.collection_targets(ALICE[0], limit=1)] == [
            ("carol", 2)
        ]


async def add_site_user(db_session, twitch_id: int, login: str) -> None:
    """Пользователь сайта (канал в журнале): как фикстура test_user, с заданным twitch-id."""
    db_session.add(
        User(
            twitch_id=str(twitch_id),
            login_name=login,
            profile_image_url=f"https://example.com/{login}.png",
            access_token="test-access-token",
            refresh_token="test-refresh-token",
            followers_count=0,
        )
    )
    await db_session.flush()


class TestRandomChannels:
    """Случайные каналы, где разыгрывались трусы (кнопки на странице 404 коллекции)."""

    @staticmethod
    async def seed(service: PantsService, db_session) -> None:
        green = PantsStyle(color=3, adj=3, noun=3)
        for channel in (10, 11, 12):
            await service.record_win(channel, BOB, ALICE, green, 3)
        # Канал 12 — аккаунт удалён (пользователя сайта нет); 13 — пользователь есть, трусов не было
        await add_site_user(db_session, 10, "chan_ten")
        await add_site_user(db_session, 11, "chan_eleven")
        await add_site_user(db_session, 13, "chan_thirteen")

    async def test_only_channels_with_transfers_and_site_user(self, service, db_session):
        await self.seed(service, db_session)

        channels = await service.random_channels(limit=10)

        assert sorted(channel.login for channel in channels) == ["chan_eleven", "chan_ten"]
        assert all(channel.avatar_url == f"https://example.com/{channel.login}.png" for channel in channels)

    async def test_order_is_random(self, service, db_session):
        await self.seed(service, db_session)

        seen = {(await service.random_channels(limit=1))[0].login for _ in range(25)}

        assert seen == {"chan_ten", "chan_eleven"}

    async def test_fewer_buttons_when_valid_channels_ran_out(self, service, db_session):
        """Валидных каналов меньше лимита — кнопок столько, сколько есть (не падаем)."""
        await self.seed(service, db_session)

        channels = await service.random_channels()  # лимит по умолчанию — 3

        assert sorted(channel.login for channel in channels) == ["chan_eleven", "chan_ten"]

    async def test_full_limit_despite_channels_without_site_user(self, service, db_session):
        """Запрос берёт каналы с запасом: кнопок ровно по лимиту, даже если среди
        случайных попались каналы без пользователя сайта."""
        await self.seed(service, db_session)
        await service.record_win(14, BOB, ALICE, PantsStyle(color=3, adj=3, noun=3), 3)
        await add_site_user(db_session, 14, "chan_fourteen")

        for _ in range(5):
            channels = await service.random_channels()
            assert len(channels) == 3
            assert {channel.login for channel in channels} <= {"chan_ten", "chan_eleven", "chan_fourteen"}

    async def test_empty_journal(self, service, db_session):
        assert await service.random_channels() == []


class TestSitemapPages:
    """Адреса страниц трусов для sitemap.xml — ``fetch_sitemap_pages`` (docs/seo.md)."""

    @staticmethod
    async def seed(service: PantsService, db_session) -> None:
        green = PantsStyle(color=3, adj=3, noun=3)
        # Порядок вставки (id и created_at растут): канал 10, канал 10, канал 12, канал 11
        await service.record_win(10, ALICE, BOB, green, 3)
        await service.record_win(10, BOB, ALICE, green, 3)
        await service.record_win(12, ALICE, CAROL, green, 3)
        await service.record_win(11, ALICE, BOB, green, 3)
        await space_out_created_at(db_session)
        # Канал 12 — аккаунт удалён (пользователя сайта нет)
        await add_site_user(db_session, 10, "chan_ten")
        await add_site_user(db_session, 11, "chan_eleven")

    async def test_collections_newest_first_with_lastmod(self, service, db_session):
        await self.seed(service, db_session)

        collections, _ = await fetch_sitemap_pages(db_session, limit=10)

        # Bob — последняя передача (четвёртая), Carol — третья, Alice — вторая
        assert [entry.login for entry in collections] == ["bob", "carol", "alice"]
        last_bob_win = (
            await db_session.execute(
                sa.select(sa.func.max(PantsTransfer.created_at)).where(PantsTransfer.winner_chatter_id == BOB[0])
            )
        ).scalar_one()
        assert collections[0].last_at == last_bob_win

    async def test_channels_only_with_site_user_newest_first(self, service, db_session):
        await self.seed(service, db_session)

        _, channels = await fetch_sitemap_pages(db_session, limit=10)

        # Свежесть каналов: 11 (id 4), 12 (id 3, без пользователя сайта), 10 (id 2)
        assert [entry.login for entry in channels] == ["chan_eleven", "chan_ten"]
        last_on_eleven = (
            await db_session.execute(sa.select(PantsTransfer.created_at).where(PantsTransfer.channel_id == 11))
        ).scalar_one()
        assert channels[0].last_at == last_on_eleven

    async def test_limit_applies_to_each_list(self, service, db_session):
        await self.seed(service, db_session)

        collections, channels = await fetch_sitemap_pages(db_session, limit=1)

        assert [entry.login for entry in collections] == ["bob"]
        assert [entry.login for entry in channels] == ["chan_eleven"]

    async def test_channel_without_site_user_does_not_take_the_slot(self, service, db_session):
        """Самый свежий канал — без пользователя сайта: канал с запасом всё равно находит
        валидный и отдаёт его по лимиту."""
        green = PantsStyle(color=3, adj=3, noun=3)
        await service.record_win(10, ALICE, BOB, green, 3)
        await service.record_win(12, ALICE, BOB, green, 3)
        await space_out_created_at(db_session)
        await add_site_user(db_session, 10, "chan_ten")

        _, channels = await fetch_sitemap_pages(db_session, limit=1)

        assert [entry.login for entry in channels] == ["chan_ten"]

    async def test_empty_journal(self, service, db_session):
        assert await fetch_sitemap_pages(db_session, limit=10) == ([], [])
