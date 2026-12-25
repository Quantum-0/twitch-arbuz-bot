"""Live-счётчики процесса для живой карты потоков ``/flowviz``.

Процесс приложения строго однопроцессный (uvicorn без ``--workers``: SSEManager,
чат-бот и MQTT-клиент живут в памяти процесса), поэтому кумулятивные счётчики
в памяти корректно отражают 100 % трафика без блокировок — все инкременты
выполняются в одном event loop. Ограничение описано в ``docs/monitoring.md``.

Как это устроено:

* ``LiveRegistry`` — накопитель кумулятивных счётчиков ``{(type, subtype): total}``.
  ``bump`` синхронный и дешёвый (инкремент dict) — его можно звать из горячих
  путей и sync-колбэков (ивенты SQLAlchemy) без ``asyncio.create_task`` на каждую
  операцию.
* ``StatisticsService.inc`` дополнительно дублирует свой инкремент в реестр
  (``bump_persisted``) — все «обычные» метрики (сообщения чата, награды,
  Heat-прокси) сразу видны live без правок точек инкремента.
* Высокочастотные метрики (SQL-запросы, команды Redis, SSE-broadcast, вызовы
  Twitch API) пишутся ТОЛЬКО в реестр (``bump``); ``flush_live_metrics`` (джоба
  раз в 10 с, dependencies.py) переносит накопленные дельты в обычную статистику —
  Redis-бакеты → таблица ``statistics`` → графики ``/stats``.
* ``rates()`` считает скорости диффом кумулятивных сэмплов (лениво сэмплит при
  каждом вызове, окно ~2 с) — этого достаточно поллингу ``/flowviz`` раз в
  секунду.

Реестр — листовой модуль: не импортирует другие модули проекта, на него может
опираться любой слой. Всё, что связывает его с остальным проектом и сторонними
библиотеками (имена метриков, httpx-клиенты Twitch, SQL-счётчик engine'а,
подкласс twitchAPI), живёт в ``services/live_instrumentation.py`` и в точках
инкремента; зависимость ``flush_live_metrics`` от статистики приходит параметром.
"""

import logging
import time
from collections import deque
from typing import Protocol

logger = logging.getLogger(__name__)

_Key = tuple[str, str]


class LiveRegistry:
    """Кумулятивные live-счётчики процесса + сэмплы для расчёта скоростей.

    ``type_`` — строковое имя метрики (значение ``StatsType``): реестр не знает
    о ``schemas`` и хранит только ``str``.
    Потокобезопасность не нужна: однопроцессное приложение с одним event loop,
    все методы синхронные и не ожидают ничего.
    """

    MAX_SAMPLES = 15
    MIN_SAMPLE_INTERVAL = 0.8

    def __init__(self) -> None:
        # Кумулятивные итоги (монотонно растут, никогда не сбрасываются) —
        # по ним считается rates().
        self._totals: dict[_Key, int] = {}
        # Дельты, ожидающие переноса в StatisticsService (только live-only
        # счётчики, пишущиеся через bump()).
        self._pending: dict[_Key, int] = {}
        self._samples: deque[tuple[float, dict[_Key, int]]] = deque(maxlen=self.MAX_SAMPLES)

    # ------------------------------------------------------------------
    # Инкремент
    # ------------------------------------------------------------------

    def bump(self, type_: str, subtype: str = "", n: int = 1) -> None:
        """Live-only инкремент: в Redis попадёт через ``flush_live_metrics``."""
        key = (str(type_), subtype)
        self._totals[key] = self._totals.get(key, 0) + n
        self._pending[key] = self._pending.get(key, 0) + n

    def bump_persisted(self, type_: str, subtype: str = "", n: int = 1) -> None:
        """Инкремент для счётчиков, уже пишущихся в Redis самим ``inc()``.

        В ``_pending`` не попадает — иначе flusher посчитал бы их дважды.
        """
        key = (str(type_), subtype)
        self._totals[key] = self._totals.get(key, 0) + n

    def take_pending(self) -> dict[_Key, int]:
        """Атомарно забрать накопленные дельты для flusher'а (и обнулить)."""
        out = {key: n for key, n in self._pending.items() if n > 0}
        self._pending.clear()
        return out

    def reset(self) -> None:
        """Полный сброс (только для тестов)."""
        self._totals.clear()
        self._pending.clear()
        self._samples.clear()

    # ------------------------------------------------------------------
    # Скорости
    # ------------------------------------------------------------------

    def sample(self, now: float | None = None) -> None:
        """Снапшот кумулятивных итогов в кольцевой буфер (не чаще раза в интервал)."""
        ts = time.monotonic() if now is None else now
        if self._samples and ts - self._samples[-1][0] < self.MIN_SAMPLE_INTERVAL:
            return
        self._samples.append((ts, dict(self._totals)))

    def rates(self, window: float = 2.0, now: float | None = None) -> dict[_Key, float]:
        """Скорости (единиц/сек) по диффу сэмплов внутри ``window`` секунд.

        Лениво добавляет свежий сэмпл, поэтому корректна при вызове с любой
        частотой (поллинг страницы раз в 1 с). При ``len(samples) < 2``
        возвращает пустой словарь.
        """
        self.sample(now=now)
        if len(self._samples) < 2:
            return {}
        last_ts, last_vals = self._samples[-1]
        # Опорный сэмпл — первый, попавший в окно (или самый старый вообще).
        ref_ts, ref_vals = self._samples[0]
        for ts, vals in self._samples:
            if ts >= last_ts - window:
                ref_ts, ref_vals = ts, vals
                break
        dt = last_ts - ref_ts
        if dt <= 0:
            return {}
        result: dict[_Key, float] = {}
        for key, total in last_vals.items():
            delta = total - ref_vals.get(key, 0)
            if delta > 0:
                result[key] = delta / dt
        return result


_registry = LiveRegistry()


def live_metrics() -> LiveRegistry:
    """Доступ к процессному синглтону реестра (без DI — см. модульный docstring)."""
    return _registry


class LiveDeltaSink(Protocol):
    """Приёмник live-дельт — роль ``StatisticsService`` в переносе.

    Описан интерфейсом, а не импортом сервиса: реестр — листовой модуль.
    """

    async def flush_live_delta(self, type_: str, subtype: str, amount: int) -> None: ...


async def flush_live_metrics(statistics: LiveDeltaSink) -> None:
    """Перенести накопленные live-дельты в Redis-бакеты статистики.

    Вызывается APScheduler-джобой ``flush_live_metrics`` (dependencies.py), которая
    передаёт сюда ``StatisticsService``. Ошибка переноса одной метрики не прерывает
    остальные; потерянная дельта влияет только на историю в /stats (live-числа в
    ``_totals`` остаются).
    """
    for (type_, subtype), amount in live_metrics().take_pending().items():
        if amount <= 0:
            continue
        try:
            await statistics.flush_live_delta(type_, subtype, amount)
        except Exception:
            logger.error("flush_live_metrics failed for %s/%s", type_, subtype, exc_info=True)
