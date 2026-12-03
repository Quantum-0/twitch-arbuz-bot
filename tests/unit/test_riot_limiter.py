"""Юнит-тесты RiotRateLimiter: скользящие окна, синхронизация с заголовками Riot, 429."""

from services.riot import RiotRateLimiter, _parse_rate_buckets


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def make_limiter(**kwargs) -> tuple[RiotRateLimiter, FakeClock]:
    clock = FakeClock()
    return RiotRateLimiter(clock=clock, **kwargs), clock


class TestAcquire:
    def test_allows_up_to_margin_of_per_second_limit(self):
        limiter, _ = make_limiter()
        # 20/с с запасом 90% → 18 слотов
        assert [limiter.acquire("ru") for _ in range(18)] == [0.0] * 18
        assert limiter.acquire("ru") > 0

    def test_denied_acquire_does_not_consume_slot(self):
        limiter, clock = make_limiter()
        for _ in range(18):
            limiter.acquire("ru")
        assert limiter.acquire("ru") > 0
        clock.now += 0.5
        # второй слот не занят: всё ещё ждём первого истечения (1 с с первого запроса)
        assert limiter.acquire("ru") > 0

    def test_slot_frees_after_window(self):
        limiter, clock = make_limiter()
        for _ in range(18):
            limiter.acquire("ru")
        assert limiter.acquire("ru") > 0
        clock.now += 1.0
        assert limiter.acquire("ru") == 0.0

    def test_wait_time_is_time_until_oldest_expires(self):
        limiter, clock = make_limiter()
        for _ in range(18):
            limiter.acquire("ru")
        clock.now += 0.25
        assert 0.7 < limiter.acquire("ru") <= 0.75

    def test_long_window_independent_of_short_one(self):
        limiter, clock = make_limiter(specs=((1000, 1), (10, 120)))
        for _ in range(9):  # 10 * 0.9 = 9 слотов на 120 с
            assert limiter.acquire("eu") == 0.0
            clock.now += 1.0
        assert limiter.acquire("eu") > 0
        clock.now += 120.0
        assert limiter.acquire("eu") == 0.0

    def test_hosts_are_independent(self):
        limiter, _ = make_limiter(specs=((1, 1),))
        assert limiter.acquire("ru") == 0.0
        assert limiter.acquire("ru") > 0
        assert limiter.acquire("eu") == 0.0

    def test_zero_limit_is_clamped_to_one(self):
        limiter, _ = make_limiter(specs=((0, 1),))
        assert limiter.acquire("ru") == 0.0
        assert limiter.acquire("ru") > 0


class TestSync:
    def test_count_header_adds_foreign_requests(self):
        limiter, _ = make_limiter()
        limiter.sync("ru", None, "18:1")
        # Кто-то уже потратил весь лимит секунды — ждём
        assert limiter.acquire("ru") > 0

    def test_count_header_below_our_requests_changes_nothing(self):
        limiter, _ = make_limiter()
        for _ in range(5):
            limiter.acquire("ru")
        limiter.sync("ru", None, "2:1")
        # Наши 5 важнее чужих 2: осталось 13 слота
        assert [limiter.acquire("ru") for _ in range(13)] == [0.0] * 13
        assert limiter.acquire("ru") > 0

    def test_foreign_requests_spread_over_window(self):
        limiter, clock = make_limiter()
        limiter.sync("ru", None, "18:1")
        assert limiter.acquire("ru") > 0
        # Равномерно по секунде: самый старый освобождается почти сразу
        clock.now += 0.06
        assert limiter.acquire("ru") == 0.0

    def test_new_limits_rebuild_windows(self):
        limiter, _ = make_limiter()
        for _ in range(18):
            limiter.acquire("ru")
        assert limiter.acquire("ru") > 0
        limiter.sync("ru", "500:10,30000:600", None)
        # Production-лимиты: 450 за 10 с — слот свободен
        assert limiter.acquire("ru") == 0.0
        for _ in range(449):
            limiter.acquire("ru")
        assert limiter.acquire("ru") > 0

    def test_same_limits_keep_windows(self):
        limiter, _ = make_limiter()
        for _ in range(18):
            limiter.acquire("ru")
        limiter.sync("ru", "100:120,20:1", None)
        assert limiter.acquire("ru") > 0

    def test_count_for_unknown_window_is_ignored(self):
        limiter, _ = make_limiter()
        limiter.sync("ru", None, "99:60")
        assert limiter.acquire("ru") == 0.0

    def test_garbage_headers_are_ignored(self):
        limiter, _ = make_limiter()
        limiter.sync("ru", "abc", "x:y,1:0,::")
        assert limiter.acquire("ru") == 0.0


class TestParse:
    def test_parse(self):
        assert _parse_rate_buckets("5:120,1:1") == [(5, 120), (1, 1)]

    def test_parse_empty_and_none(self):
        assert _parse_rate_buckets(None) == []
        assert _parse_rate_buckets("") == []

    def test_parse_rejects_zero_window(self):
        assert _parse_rate_buckets("5:0") == []


class TestBlock:
    def test_block_delays_host(self):
        limiter, clock = make_limiter()
        limiter.block("ru", 2.0)
        wait = limiter.acquire("ru")
        assert 1.9 < wait <= 2.0
        clock.now += 2.0
        assert limiter.acquire("ru") == 0.0

    def test_block_keeps_longest(self):
        limiter, _ = make_limiter()
        limiter.block("ru", 5.0)
        limiter.block("ru", 1.0)
        assert limiter.acquire("ru") > 4.9

    def test_reset_clears_everything(self):
        limiter, _ = make_limiter()
        for _ in range(18):
            limiter.acquire("ru")
        limiter.block("eu", 100.0)
        limiter.reset()
        assert limiter.acquire("ru") == 0.0
        assert limiter.acquire("eu") == 0.0


class TestPerHostLimits:
    """Лимиты считаются на регион: справочник и окна — свои у каждого хоста."""

    def test_limits_are_per_host(self):
        limiter, _ = make_limiter()
        limiter.sync("ru", "1:1", None)
        limiter.sync("eu", "2:1", None)
        assert limiter.acquire("ru") == 0.0
        assert limiter.acquire("ru") > 0  # 1/с
        assert limiter.acquire("eu") == 0.0  # int(2 * 0.9) = 1/с
        assert limiter.acquire("eu") > 0

    def test_other_host_limits_do_not_reset_counters(self):
        limiter, _ = make_limiter(specs=((1, 1),))
        assert limiter.acquire("ru") == 0.0
        limiter.sync("eu", "5:1", None)
        limiter.sync("asia", "500:10,30000:600", None)
        assert limiter.acquire("ru") > 0  # окно ru с нашим запросом уцелело

    def test_reset_returns_to_default_limits(self):
        limiter, _ = make_limiter()
        limiter.sync("ru", "500:10,30000:600", None)
        limiter.reset()
        limiter.sync("ru", None, "17:1")
        assert limiter.acquire("ru") == 0.0
        assert limiter.acquire("ru") > 0  # снова 18/с, а не 450/10 с

    def test_hostile_count_headers_are_ignored(self):
        assert _parse_rate_buckets("20:²") == []
        assert _parse_rate_buckets("20:" + "9" * 5000) == []
        limiter, _ = make_limiter()
        limiter.sync("ru", "20:²,1:1", "²:1," + "7" * 5000 + ":1")
        assert limiter.acquire("ru") == 0.0
