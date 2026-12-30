# Redis: что лежит, сроки жизни и сброс из админки

Один инстанс (`settings.redis.url`), один клиент в `container.py`: `redis` (`decode_responses=True`).
Персистентности нет (`redis.conf`: `save ""`, `appendonly no`) — перезапуск Redis оставляет пустой инстанс,
приложение это переживает. Всё, что обязано жить дольше, лежит в PostgreSQL.

## Стейт чат-бота

`RedisStateManager` (`services/redis_state_manager.py`): ключи
`sm:{channel}:{command}:{user}:{param}` и индексные множества
`idx:{channel|command|user|param}:{значение}` (для выборок по части измерений). Индексы
без TTL — их чистит keyspace-listener по событиям `expired`/`del` (подписка на
`__keyevent@0__:*`, то есть на базу с индексом 0).

TTL ключа — по фактическому сроку жизни значения, а не «дефолтные сутки»:

| Что | TTL | Где задаётся |
|---|---|---|
| Кулдауны базовых классов команд и TTS (занимаются через `take_cooldown`) | ровно длительность КД | `twitch/chat/base/cooldown.py` |
| Кулдауны «что за игра», `!бан`, `!сменитьтрусы`, КД целей `!трусы`; `CALL_COUNT`, `LAST_APPLY` | длительность КД + 60 с | `cooldown_ttl()` в `twitch/state_manager.py` |
| Стейт розыгрыша трусов (`user`, `participants`, `raffle_info`) | 5 мин | `RAFFLE_STATE_TTL_SEC` в `twitch/chat/commands/pants.py` |
| Лурк | 4 ч | `LURK_MAX_AGE_SEC` в `twitch/chat/commands/lurk.py` |
| Остальное: «упавший кубик», запоминаемые результаты | 24 ч (дефолт менеджера) | `container.py:state_manager` |

Кулдаун проверяется сравнением timestamp, поэтому ключу достаточно пережить сам кулдаун.
Кулдауны `take_cooldown` занимает одна команда `SET NX EX` (`RedisStateManager.set_state_nx`):
пока ключ есть, кулдаун действует, и два одновременных вызова не проходят оба
(`docs/chatbot.md`, «Кулдаун»). При сбое Redis вызов считается занявшим ключ (fail-open,
как `set_state`: команда не остаётся без ответа) — в отличие от `Cache.set_str_nx`,
который при сбое бросает (см. «Недоступный Redis»).
Время старта розыгрыша хранится в `raffle_info` (`started_at`): розыгрыш старше
`RAFFLE_MAX_DURATION_SEC` считается потерянным (рестарт или сбой убил фоновую задачу
финишёра) и чистится при первом же обращении — `get_live_raffle_target`.

## Кэш и служебные ключи

| Ключ | TTL | Что |
|---|---|---|
| `cache:profile:is_live:{twitch_id}` / `cache:profile:followers:{twitch_id}` | 2 мин | профиль: онлайн-статус и число фолловеров из Helix (`routers/web/pages.py`) |
| `cache:profile:tt_rank:{login}` | 1 ч (5 мин при сбое twitchtracker) | ранг TwitchTracker в профиле (`services/twitchtracker.py`); `unavailable` — сервис не ответил |
| `cache:twitch:rewards:{twitch_id}` | 10 мин | награды канала |
| `cache:online_streams` | 5 мин | множество логинов онлайн-стримов |
| `cache:steam:app_is_utility:{app_id}` | 30 дней | признак «стримерская утилита» в Steam |
| `cache:bans:u:{twitch_id}` | до 60 с | баны пользователя (сбрасывается при изменении) |
| `cache:overlay_cmds:{channel_id}:{name}` | 15 мин | временные команды оверлеев |
| `cache:landing:users_count` | 1 ч | счётчик пользователей для JSON-LD |
| `cache:eventsub:overlay:{twitch_id}` / `:users` | 10 мин / 24 ч | heartbeat оверлея / реестр каналов с подписками |
| `cache:eventsub:reward:{alive,sub}:{twitch_id}` / `:users` | 3 мин, 30 мин / 24 ч | heartbeat, отметка «подписка есть», реестр каналов |
| `cache:reward_redemption:{id}` | 1 ч | дедуп обработки выкупа награды |
| `cache:revocation_notified:{twitch_id}` | 24 ч | дедуп уведомления об отзыве подписки |
| `cache:reward_autofulfill_notified:{id}:{reward}` | 24 ч | дедуп уведомления о выключенном автополнении |
| `cache:shoutout:cd:{twitch_id}` / `:target:{twitch_id}` | 2 мин / 1 ч | лимиты шаутаутов Twitch |
| `cache:follow_admin_check:{user.id}` | 30 мин | троттл фоновой проверки фоллоу |
| `cache:telegram:restart_notify_cd:{user.id}` | окно рестарта стрима | защита от дубля уведомления |
| `cache:telegram:test_event:{user.id}:{kind}` | 15 мин | состояние доставки тестового события из панели: итог для строки статуса и `message_id` тестового поста о начале (`services/telegram_test_events.py`) |
| `rate_limit:{ключ}` | окно лимита (30–600 с) | счётчики `Cache.check_rate_limit`: временные команды оверлеев, обрыв звёздочки, кнопки док-панели словотрона, привязка Riot, выдача бана, чат расширения, тестовые события Telegram (`tg_test:*`), загрузка своих картинок «Звёздочки» (`star_image_upload:{user_id}` — 5 за 10 минут, `docs/overlays.md`). Недоступный Redis — 503, запрос не пропускается |
| `twitch:app_access_token` | 5 мин | токен приложения |
| `twitch:refresh:{user.id}`, `ma:refresh:{user.id}` | 60 с | локи обновления токенов |
| `sse:grace:{twitch_id}:{channel}` | 15 с | окно переподключения SSE-клиента |

### Недоступный Redis

`Cache` (`services/cache.py`, полная таблица — в docstring класса) различает кэш и защиту:

- Чтение и запись кэша глушат ошибку (промах / запись, которая пересоздастся);
  `no_error=False` — исключение наружу.
- `check_rate_limit` и `set_str_nx` (дедуп) бросают: лимит, перестающий действовать
  именно при сбое, не защищает. Роуты с лимитом отвечают через
  `routers.helpers.enforce_rate_limit`: превышение — 429 (для оверлеев OBS — мягкий
  `{"status": "rate_limited"}` с 200), сбой Redis — 503, защищаемое действие не выполняется.
- `set_str_nx(..., fail_open=True)` — только уведомления (revocation, autofulfill): дубль
  уведомления допустим, потеря — нет. Дедуп доставок наград — строгий: при сбое роут ведёт
  его в памяти процесса (`docs/overlays.md`).

## Что сбрасывать нельзя

Это данные, а не кэш; ни одна группа сброса их не трогает:

- `statistics:bucket:*`, `statistics:channels:*` — несброшенная статистика (выгружается
  в PostgreSQL каждые 10 минут, TTL 2 ч);
- `server_metrics:buffer` / `:prev` / `:last` — буфер и счётчики метрик хоста
  (агрегация раз в 6 часов);
- `pg_stats:prev` — прошлый снимок счётчиков PostgreSQL (дельты метрик).

## Сброс из админки (`/admin`)

Секция «Сброс кэша и стейта Redis»: отмечаются группы, для стейта по каналу или
пользователю указывается область, кнопка «Сбросить выбранное» с `confirm()`. Рядом с
каждой группой — число записей прямо сейчас.

Реестр групп — `GROUPS` в `services/cache_reset.py` (он же рендерит список на странице):

| id | Группа | Что удаляется |
|---|---|---|
| `state_all` | Стейт команд — всё | все `sm:*` и `idx:*` |
| `state_channel` | Стейт команд — по каналу | `sm:{логин}:*` |
| `state_user` | Стейт команд — по пользователю | `sm:*:*:{twitch_id или логин}:*` по всем каналам, включая `COMMON` |
| `user_list` | Активные зрители | `UserListManager` — память процесса, не Redis |
| `twitch_api` | Ответы API Twitch и Steam | `cache:twitch:*`, `cache:online_streams`, `cache:profile:is_live:*`, `cache:profile:followers:*`, `twitch:app_access_token`, `cache:steam:*` |
| `web_cache` | Кэш страниц | `cache:bans:*`, `cache:overlay_cmds:*`, `cache:landing:*`, `cache:profile:tt_rank:*` |
| `rate_limits` | Рейт-лимиты и кулдауны | `rate_limit:*`, `cache:shoutout:*`, `cache:follow_admin_check:*`, `cache:telegram:restart_notify_cd:*` |
| `eventsub_markers` | Маркеры EventSub | `cache:eventsub:*`, `cache:reward_redemption:*`, `cache:revocation_notified:*`, `cache:reward_autofulfill_notified:*` |

Правила:

- Ключ вне всех групп считается данными и не сбрасывается никогда. Новый вид ключей —
  определите его в группу (или осознанно оставьте несбрасываемым) и добавьте строку
  в таблицу выше.
- Реестры `cache:eventsub:overlay:users` и `cache:eventsub:reward:users` исключены из
  `eventsub_markers`: без них фоновые джобы не найдут подписки, которые сами не удалятся.
- Стейт удаляется вместе с записями индексных множеств сразу
  (`RedisStateManager.reset_state`), не дожидаясь keyspace-событий; остальные группы —
  `SCAN` + удаление батчами по 500, без `KEYS`.
- Сброс стейта снимает все кулдауны разом и забывает идущие розыгрыши, лурк и
  запоминаемые результаты — это ожидаемый эффект.

Ручки (`routers/api/admin_api.py`, доступ — HTTP Basic админки **и** сессия):

- `GET /api/admin/cache/stats?channel=&user=` — число записей в каждой группе, число
  несбрасываемых ключей и всего ключей; у групп с областью без канала/пользователя
  `count: null`.
- `POST /api/admin/cache/reset` — тело `{"groups": [...], "channel": "...", "user": "..."}`;
  группе без её области — 400 до любого удаления; Redis недоступен — 503.

## Тесты

`tests/unit/test_cache.py` (кэш, дедуп и лимиты — в том числе при недоступном Redis),
`test_rate_limit.py` (помощник `enforce_rate_limit` и роуты с лимитом),
`tests/unit/test_redis_state_manager.py` (сброс стейта и чистка индексов),
`test_cache_reset.py` (классификация ключей, счётчики, сброс), `test_admin_cache_api.py`
(ручки), `tests/front/test_admin_page.py` (страница).
