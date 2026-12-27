# Авторизация и токены

> Справочник. При изменении поведения — обнови этот файл в том же коммите.

## Twitch OAuth (основной вход)

- `GET /login` → редирект на Twitch authorize; `GET /login-callback`
  (`routers/web/service_routes.py`): обмен `code` → access/refresh (twitchAPI),
  `get_self`, upsert `User`, `session["user_id"]` → редирект в `/panel`.
  `GET /logout` — очистка сессии.
- Токены шифруются при записи в БД property-сеттерами `EncryptedString`
  (`database/models.py`); хранится и `twitch_token_expires_at`.
- Фоновая `login_callback_task` (после логина): подтягивание фолловеров,
  `set_bot_moder` (бот становится модератором канала — только на этом этапе),
  сверка EventSub-подписок (raid, награды мемкоинов/стикеров, stream.online/offline)
  и отписка лишних. Ранний выход при выключенных фичах запрещён — иначе старые
  подписки не отписываются. Дополнительно `follow_check.py` фоново перепроверяет
  `followed_to_admin` (троттл 30 мин).

## Refresh токенов

`services/twitch_token_service.py`: фоновый refresh (cron */6ч) с порогом 10 минут
до истечения, per-user Redis-лок, ретраи. `TwitchTokenExpiredError` → юзеру
показывается «переавторизуйтесь». Имя/аватар юзера обновляются при перелогине.

## Клиент Twitch API (`twitch/client/twitch.py`)

Три транспорта, у каждого своя роль:

- **twitchAPI от бота** — клиент с токенами бот-аккаунта из env (`_build_bot_client`). 401 от
  Helix библиотека гасит сама: обновляет токен по refresh-токену и повторяет запрос один раз.
  Если и повтор отклонён при чтении списка подписок, клиент пересобирается на том же
  refresh-токене. Список подписок приложения, отправка и удаление сообщений, модерация.
- **twitchAPI от пользователя** — `_user_twitch_client(user)`: на каждый вызов, с
  актуальным токеном пользователя от `TwitchTokenService`. Награды и редемпшны,
  модераторы, фолловеры, расширения.
- **Прямые запросы к Helix (`httpx`)** — там, где twitchAPI не отдаёт статус ответа
  или требует лишний скоуп: shoutout, смена категории, подписки EventSub, «все награды
  канала», сообщения расширения, обмен кода авторизации. Один общий `httpx.AsyncClient`
  на экземпляр `Twitch` с таймаутом 10 с, соединения переиспользуются; закрывается при
  остановке приложения (`Twitch.close`, `dependencies.py:lifespan`).

**App access token** (client_credentials grant) получается в одном месте —
`Twitch._get_app_access_token`, кэш в Redis (`twitch:app_access_token`, 5 мин); `client_secret`
уходит в теле запроса, не в query (httpx пишет адрес каждого запроса в лог, трейсер — в атрибуты
спана). Если Helix отклонил закэшированный токен (401), подписка берёт токен заново и повторяет
запрос один раз.

**Подписки EventSub.** Один метод на все типы — `Twitch.subscribe(user, sub_type)` и реестр
`_EVENTSUB_KINDS` (версия и условие по id канала); `subscribe_raid`, `subscribe_stream_online`
и прочие — обёртки в одну строку. Отписка — `Twitch.unsubscribe_by_type(user, sub_type)`:
снимает все подписки канала этого типа, включая дубликаты. Подписка на отдельную награду
(`subscribe_reward`), на сообщения чата (`subscribe_chat_messages`) и «на все награды канала»
(`subscribe_channel_rewards`) идут через тот же `_create_subscription`. Новый тип подписки —
запись в `_EVENTSUB_KINDS`, а не очередная копия POST-блока.

Список подписок приложения (`get_subscriptions`) держится в памяти 5 секунд — каждый вызов
листает у Helix все подписки; созданная или снятая через клиент подписка сбрасывает кэш.
Пересборка подписок на чаты (`ChatBot.update_bot_channels`) идёт на старте и только когда
в панели меняется сам флаг `enable_chat_bot` (`routers/api/user_api.py:update_settings`).

**Ошибки.** `TwitchApiError` — Helix ответил ошибкой на прямой запрос (статус и тело;
`send_chat_message` после него повторяет отправку через twitchAPI). `TwitchTokenExpiredError` —
токен пользователя мёртв, нужна повторная авторизация (`_reauth_on_auth_error`). Подписка,
которую Twitch не создал, падает с `httpx.HTTPStatusError` — статус смотрит вызывающий роутер
(409 — подписка уже есть). Проблемы награды `Twitch.validate_reward_subscription` возвращает
кодами `RewardProblem`; тексты для панели — `REWARD_PROBLEM_TEXTS` в
`routers/api/user/checks.py`.

## Уровни доступа (`routers/security_helpers.py`)

- `user_auth` — залогиненный; `user_auth_optional` — аноним или юзер. Общий код —
  `_authorize` (бан-гейт, атрибуты span'а, фоновые эффекты); пользователь грузится
  одним загрузчиком `services/users.py:load_user` со связями `USER_RELATIONS`
  (остальные копии такого запроса сводятся туда по мере рефакторинга). Оба
  проверяют site-бан (см. `docs/bans.md`).
- Подзависимости — точки подмены в тестах (`dependency_overrides`, фикстура
  `auth_side_effects_override`): `get_bans_service`, `get_user_interactor`,
  `get_follow_checker`. Catch-all «ради тестов без контейнера» нет.
- Фоновые эффекты авторизованного запроса — через `spawn_logged_task`: отметка
  `interacted_at` (`services/user_activity.py`, два троттлинга по 15 с: в памяти
  процесса — внутри периода сессия БД не открывается вовсе, запросов без похода в
  базу здесь почти все; в UPDATE — истина в последней инстанции, порог и запись в
  часах БД, зона сессии на проде MSK — порог от приложения в UTC давал бы окно
  ~3 ч) и перепроверка `followed_to_admin` (троттл 30 мин по Redis). Транзакцию
  зависимости не коммитят: граница — у хендлера и `get_db`.
- `staff_auth` — модераторы/админ: `utils/staff.py:is_staff` (тот же список
  логинов, что у модерации референсов). Видны «Сервер», «Модерация», бейджи.
- `admin_auth` — HTTP Basic, только админ (`ADMIN_LOGIN = quantum075`).
- Страницы `/admin` и `/admin/boosters` — тройной гейт в роуте: `user_auth` + `admin_auth` +
  логин владельца (`ADMIN_LOGIN`). Ручки `/api/admin/*` — `admin_auth`; часть из них дополнительно
  требует сессию (`user_auth`), ручки реестра бустеров — только `admin_auth`
  (docs/redis.md, docs/boosty.md).

## Защита веб-слоя и принятые риски

- **Cookie сессии** (`main.py`): `HttpOnly` и `SameSite=Lax` — всегда; `Secure` — при
  `SESSION_COOKIE_HTTPS_ONLY=true` (на проде). Вторая линия CSRF —
  `SessionCrossSiteGuardMiddleware`: POST/PUT/PATCH/DELETE с cookie сессии получает
  403, если пришёл с чужого сайта — `Sec-Fetch-Site: cross-site` либо `Origin`, чей
  хост не совпадает с `Host` запроса. `X-Forwarded-Host` не учитывается: прокси его
  не ставит (передаёт `Host` публичного имени), прийти он может только от клиента.
  Запрос без обоих признаков проходит. Запросы без cookie сессии не затрагиваются:
  оверлеи OBS и док-панели (секрет в заголовке), вебхуки Twitch, расширение Twitch,
  curl с ключом.
- **Вебхуки EventSub** (`routers/security_helpers.py:verify_eventsub_signature`):
  подпись HMAC и свежесть `Twitch-Eventsub-Message-Timestamp` (±10 минут) — подпись
  не защищает от повтора перехваченной доставки.
- **Внешний ключ TTS** (`docs/tts.md`): основной маршрут — `POST /api/user/tts` с
  заголовком `X-TTS-Key`. Маршрут с ключом в пути помечен устаревшим (`deprecated` в
  OpenAPI) и оставлен для сохранённых интеграций: ключ в URL попадает в логи прокси —
  ключ выдаёт себе сам владелец канала.
- **Токены бота** (`regenerate_bot_token.py`): пишутся в `.bot_tokens.env` (0600, в
  `.gitignore`), в stdout — только путь.
- **Продовые адреса и секреты** — только в env (`docs/architecture.md`,
  «Конфигурация»); обязательные без дефолта: `BASE_URL`, `TELEGRAM_SERVICE_API_KEY`.

### Принятые риски

- **Свежесть метки EventSub — 10 минут.** Окно — по рекомендации Twitch. Ретрай Twitch
  приходит с исходной меткой, поэтому доставка, добравшаяся позже окна (простой дольше
  10 минут), получит 403 и потеряется, а неудачи копятся к
  `notification_failures_exceeded`. Принято: защита от повтора важнее, а простой
  дольше 10 минут — инцидент и без того. Расширяется одной константой
  (`EVENTSUB_MAX_TIMESTAMP_SKEW_S`).
- **TTS-сервис по `http://`.** `TTS_API_URL` может быть http-адресом — тогда
  `TTS_API_TOKEN` и текст озвучки уходят по открытому каналу до TTS-сервиса. Принято:
  адрес и протокол выбирает владелец в env; продовый адрес в коде не хранится
  (дефолт — localhost).

## Другие провайдеры

- **Steam OpenID**: `/auth/steam` → `/auth/steam/callback` → привязка профиля
  (команда `!стим`, ссылка в `!ссылки`); отвязка `POST /api/user/steam/unlink`
  (`routers/web/steam_routes.py`).
- **Telegram Login OIDC**: `/auth/telegram/*` — привязка личного TG; обмен code
  и JWKS идёт через релей twibot-tg (`services/telegram_oidc.py`, `docs/telegram.md`).
- **Memealerts OAuth**: `/memealerts/auth` → `/memealerts/callback`
  (см. `docs/memecoins.md`).
- **Riot Sign On (RSO)**: `/auth/riot` → `/auth/riot/callback` — привязка Riot-аккаунта
  (Authorization Code + PKCE, state в сессии). Работает только при заданных
  `RIOT_RSO_CLIENT_ID/SECRET`: клиент выдаёт Riot после одобрения production-заявки.
  Токены не хранятся — код сразу меняется на PUUID через `/riot/account/v1/accounts/me`.
  До RSO привязка — по Riot ID: `POST /api/user/riot/link`, отвязка
  `POST /api/user/riot/unlink` (`routers/api/user/riot.py`, `services/riot_oauth.py`,
  `docs/riot.md`).

Ключевые файлы: `routers/web/service_routes.py`, `routers/security_helpers.py`,
`services/users.py`, `services/user_activity.py`,
`services/twitch_token_service.py`, `twitch/client/twitch.py`,
`database/models.py` (User, EncryptedString),
`main.py` (cookie сессии, `SessionCrossSiteGuardMiddleware`), `config.py`.
