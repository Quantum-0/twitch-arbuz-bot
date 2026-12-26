# Telegram-интеграция: уведомления о начале/окончании/перезапуске стрима

> **Дата фиксации поведения:** 2026-10-04.
>
> **Правило:** при любом изменении поведения Telegram-интеграции (настройки, кейсы
> падения, топики MQTT, ключи Redis, колонки БД) — **обязательно обнови этот файл**
> в том же коммите/PR. Устаревшая документация хуже отсутствующей.

## Статус реализации (на дату фиксации)

Спецификация ниже — **целевая модель**, согласованная с владельцем. Реализация:

- ✅ 2026-10-04, в проде: доставка результатов `telegram/result/{request_id}`
  (раньше результаты не доходили из-за несовпадения топиков).
- ✅ 2026-10-04, имплементировано в коде (деплой ожидает): целевая модель целиком —
  дебаунс `stream.offline` (отложенная джоба `stream_offline_deferred:*` +
  проверка Get Streams), notify-CD (`telegram:restart_notify_cd:*`),
  упразднение Redis-маркера `telegram:stream_restart:*` и edit-ветки,
  настройка `AppSettings.stream_restart_window_minutes`.
- ✅ 2026-10-06, имплементировано в коде (деплой ожидает): привязка личного
  Telegram (`telegram_user_id`) — приватные чаты по deep-link + Telegram Login
  (OIDC, кнопка в разделе «Интеграция с Telegram» панели); TG-уведомления при отзыве авторизации
  Twitch (revocation) с дедупом на 24 ч.
- ✅ 2026-10-11, имплементировано в коде (деплой ожидает): обмен code и fetch
  JWKS в Telegram Login идут через релей TG-микросервиса (`/api/oauth/token`,
  `/api/oauth/jwks`) — у хоста основного сервиса нет доступа к Telegram;
  сохранение `telegram_username` (OIDC + приватные `chat_connected`).
- ✅ 2026-11-28, имплементировано в коде (деплой ожидает): `redirect_uri`
  Telegram Login собирается из `BASE_URL` + путь роута колбэка, настройка
  `TELEGRAM_LOGIN_REDIRECT_URL` убрана.
- ✅ 2026-12-17, в проде с 18.12.2026 (TWI-2): клипы и яркие моменты — журнал доставок
  `clip_deliveries` и QoS 1, пост с автором/каналом/категорией/стримом и кнопками, настройка
  ориентации видео (`clips_orientation`), страница «История загрузки клипов» (спецификация —
  `clips.md`); поля MQTT `parse_mode`/`inline_buttons`/`idempotent` и `message_link` в результате;
  `/api/chat_status` при временных ошибках Telegram отвечает 502.
- ✅ 2026-12-26, имплементировано в коде (деплой ожидает; TWI-41): кнопки-ссылки под
  постом «начало стрима» — настройка `stream_buttons` (список «Текст | ссылка», проверка
  при сохранении, по умолчанию одна кнопка «Смотреть»); `send_message` шлюза принимает
  `inline_buttons`.
- ✅ 2026-12-26, имплементировано в коде (деплой ожидает; TWI-42): окончание стрима —
  поведение `edit` (пост о начале заменяется на текст об окончании), в шаблоне об окончании
  `{title}`/`{category}`/`{length}`, данные стрима `last_stream_meta`, кнопки под сообщением
  об окончании (`stream_offline_buttons`); twibot-tg — `inline_buttons` в `edit_message`.
- После деплоя на прод — актуализировать этот список.

## Архитектура и смежный сервис

```
twitch-bot (vds-msk)  ⇄  MQTT/EMQX (префикс топиков: twibot/)  ⇄  twibot-tg (vds-ams)  →  Telegram Bot API
```

- **Основной сервис** (этот репозиторий): EventSub Twitch, настройки, логика
  уведомлений, планировщик (APScheduler, SQL jobstore).
- **TG-микросервис** — соседний репозиторий: **`../twibot-tg`**
  (прод: ssh `vds-ams`, `~/twibot-tg`, docker compose, контейнер `twibot-tg`).
  aiogram 3: long polling,
  выполняет MQTT-команды → Bot API, отдаёт результаты и события о подключении
  чатов. HTTP API: `/api/healthcheck`, `/api/connect` (генерация deep-link),
  `/api/chat_status` (проверка, что бот не кикнут), `/api/oauth/token` и
  `/api/oauth/jwks` (релей Telegram Login — обмен code → id_token и JWKS;
  все под `X-Api-Key`), debug-ручки под API-ключом.

  **Контракт `/api/chat_status`:** `member=false` — только когда Telegram
  прямо сказал, что бота в чате нет (`TelegramBadRequest`/`TelegramForbiddenError`).
  Любая другая ошибка Telegram (сеть, 5xx, флуд-лимит) — HTTP 502: twitch-bot
  при не-200 привязку не трогает (иначе временный сбой выглядел как «бот
  кикнут» и сбрасывал привязку чата).

Всё, что касается отправки/удаления/редактирования сообщений и подключения
чатов, нужно искать в **обоих** репозиториях.

### Надёжность MQTT-соединения (twitch-bot)

`MQTTClient.lifespan` (`services/mqtt.py`) держит подключение супервизором:
при обрыве связи (смерть слушателя `__listen` / `MqttError`) — автоматический
реконнект с экспоненциальным backoff 1..60с; при недоступности брокера на
старте приложение работает в деградированном режиме, супервизор ретраит в
фоне. Пока подключения нет (`is_alive=False`), `publish` дропает сообщения с
`logger.error` (→ GlitchTip). Ретраев отправки на уровне сообщений нет —
упавшая отправка уведомления не повторяется.

`publish(topic, data, *, qos=0) -> bool`: True — брокер принял (для QoS 1 —
пришёл PUBACK, таймаут 10 с), False — команды в брокере нет. Дефолт QoS 0
(fire-and-forget) оставлен для всех старых команд; QoS 1 идёт только там, где
вызывающий умеет повторять безопасно (журнал доставок клипов, `clips.md`).
Подписка twitch-bot — QoS 1: по MQTT доставленный QoS = min(QoS публикации,
QoS подписки), очередь на стороне twibot-tg (persistent-сессия) работает
только при подписке с QoS ≥ 1.

## Общая константа W

`W` — окно перезапуска, задержка подтверждения окончания и CD сообщений о
рестарте. Одна величина на всё:

- Конфиг: `AppSettings.stream_restart_window_minutes` (`config.py`),
  env `STREAM_RESTART_WINDOW_MINUTES`, **дефолт 15**, в `.env` не задаём.

## Настройки (таблица `telegram_settings`)

Колонки стрим-уведомлений:

| Колонка | Значения | Смысл |
|---|---|---|
| `stream_notification_enabled` | bool | Мастер-выключатель уведомлений о стриме |
| `stream_chat_id` | str | Привязанный чат (канал/группа/приват) |
| `stream_message_template` | text | Шаблон «начало стрима»: `{streamer}` `{title}` `{category}` `{link}` `{login}` (ник латиницей) |
| `stream_buttons` | text | Кнопки-ссылки под постом «начало стрима»: по кнопке в строке `Текст \| ссылка`; `NULL` — по умолчанию (`Смотреть \| {link}`), `""` — без кнопок |
| `stream_offline_behavior` | `delete` \| `message` \| `edit` \| `keep` | Действие при **подтверждённом** окончании: удалить пост о начале / отправить «Завершён» новым сообщением / тем же текстом отредактировать пост о начале / ничего |
| `stream_offline_message_template` | text | Шаблон «окончание» — один на `message` и `edit`: `{streamer}` `{login}` `{link}` `{title}` `{category}` `{length}` |
| `stream_offline_buttons` | text | Кнопки-ссылки под сообщением об окончании (тот же формат): `NULL` — по умолчанию (`Канал \| {link}`), `""` — без кнопок; при `edit` заменяют кнопки поста о начале |
| `stream_restart_behavior` | `notify` \| `silent` \| `edit` | Поведение при перезапуске < W (см. ниже; `edit` ≡ `silent`, сохранён для совместимости; дефолт новых записей — `silent`) |
| `stream_restart_message_template` | text | Шаблон «перезапуск»: `{streamer}` `{link}` |
| `stream_link_preview_enabled` | bool | Превью ссылок в сообщениях |
| `last_stream_message_id` | str | TG message_id текущего поста «начало стрима» (для `delete` и `edit`) |
| `last_stream_offline_message_id` | str | TG message_id последнего «Завершён» (отдельного сообщения, отредактированного поста или fallback; в целевой модели записывается, но не читается) |
| `last_stream_meta` | jsonb | Данные стрима на момент отправки поста о начале: `streamer`, `login`, `title`, `category`, `started_at` (ISO) — для текста и кнопок об окончании. Сбрасывается вместе с `last_stream_message_id` |

Дефолтные тексты: `🔴 {streamer} начинает стрим!` + title/category/link,
`Стрим {title} завершён.` + новая строка + `Длительность: {length}.`,
`🟠 Стрим упал, но был перезапущен.` При ошибке форматирования шаблона (неизвестное поле,
обращение по индексу или атрибуту — `{title.upper()}`, неверная спецификация) — fallback
на дефолт (с warning в лог).

### Текст об окончании: `{length}` и данные стрима

В конце стрима Get Streams уже пуст, поэтому данные стрима (отображаемое имя, ник,
название, категория, `started_at` события `stream.online`) сохраняются в
`last_stream_meta` при отправке поста о начале (`handle_stream_online`). Быстрый
перезапуск их не трогает: пост о начале один, длительность считается от первого старта.

- `{length}` — от `started_at` до **момента события** `stream.offline`. Момент
  фиксируется в `handle_stream_offline` и уходит в kwargs джобы (`offline_at`, ISO),
  в том числе в её перепланирования, — иначе к длительности прибавилось бы окно
  подтверждения W. Формат: `2ч 15м`, `45м`, короче минуты — «меньше минуты».
- `{title}` — название; пустое (стрим не успел появиться в Get Streams) — ник стримера.
- `{streamer}`, `{login}`, `{link}` — из `last_stream_meta`, без них — по `login_name`
  пользователя, как раньше. `{category}` — категория или пустая строка.
- Данных нет (пост о начале не отправлялся — например, стрим шёл до включения
  уведомлений, или джоба поставлена до появления `offline_at`): `{length}` → «—».
- Битый JSON в `last_stream_meta` читается как «данных нет» и не мешает окончанию.

### Кнопки под постами о стриме (`stream_buttons`, `stream_offline_buttons`)

Разбор и подстановка — чистый модуль `services/stream_buttons.py`; им пользуются
API (`POST /api/user/telegram/settings`), `handle_stream_online` и окончание стрима.
Список поста о начале — `stream_buttons` (умолчание `Смотреть | {link}`), сообщения
об окончании — `stream_offline_buttons` (умолчание `Канал | {link}`); правила одни.

- Значение: `NULL` — список по умолчанию; `""` (или одни пробелы) — пост без кнопок;
  иначе — по кнопке в строке `Текст | ссылка`, пустые строки пропускаются.
- Лимиты Telegram: до 8 кнопок (twibot-tg кладёт их одной строкой клавиатуры), текст 1–64,
  ссылка ≤255 — длина считается в UTF-16 единицах, как в самом Telegram; само поле — до 4096.
- Ссылка начинается с `http://`, `https://` или `tg://`, и после схемы что-то есть (голые
  `https://`, `https:///path`, `tg://` Telegram не принимает, а с одной такой кнопкой — весь
  пост); без пробелов и невидимых/управляющих символов (Unicode Cc, Cf, Cs). Ссылка из одного
  `{link}` допустима: при проверке заменяется адресом стрима. В тексте кнопки запрещены только
  управляющие символы и одиночные суррогаты (Cc, Cs) — ZWJ/ZWNJ составных эмодзи разрешены.
- Плейсхолдеры в тексте и ссылке: `{streamer}`, `{title}`, `{category}`, `{link}` (как в
  шаблоне поста) и `{login}` — ник канала латиницей. Подстановка — строгая замена известных
  имён (не `str.format`): одиночная «{» не ломает отправку, доступ к атрибутам через
  плейсхолдер невозможен.
- При сохранении неверная строка — 400 «Ничего не сохранено. Ошибка в списке кнопок: Строка 2:
  ожидается „Текст | ссылка“» (для кнопок об окончании — «…в списке кнопок об окончании: …»):
  в запросе приходят и шаблоны, не сохраняется ничего из него. Оба списка проверяются до
  любых записей. Неизвестный плейсхолдер — тоже ошибка. Те же правила повторены в панели
  (`static/js/panel-telegram.js`) для мгновенной подсказки; истина — модуль (константы панели
  сверяются с ним тестом). Предпросмотр показывает кнопки с подставленными значениями и
  помечает те, чья ссылка сломается на реальном значении, — «будет пропущена после подстановки».
- При отправке кнопка, ставшая некорректной после подстановки (пробел, невидимый символ,
  лишняя длина или пустый хост в значении плейсхолдера), пропускается с warning: одна плохая
  кнопка роняет весь пост в Telegram, поэтому пост уходит без неё. Список, не проходящий
  разбор (данные испорчены мимо API), заменяется кнопками по умолчанию своего списка.
  Ссылки в эти логи не пишутся — в них бывает токен личного кабинета стримера.
- Кнопки уходят в `telegram/send_message` полем `inline_buttons`, только когда список
  не пуст; при `edit` — в `telegram/edit_message` всегда списком (пустой убирает кнопки
  поста о начале). `{length}` в кнопках не подставляется — только в тексте об окончании.
  Сообщение о перезапуске — без кнопок. Если Telegram отклонил пост, в warning
  `telegram/result` адреса в тексте ошибки заменяются на `<url>` (Telegram цитирует
  отклонённую ссылку кнопки).

Прочие группы той же таблицы (вне рамок этого документа): клипы и яркие
моменты (`clips_*`, `last_clip_date`, `last_highlight_date` — спецификация и
таблица колонок в `clips.md`), AI-стикеров (`stickers_*`), заготовки моста
чатов (`twitch_to_tg_enabled`, `tg_to_twitch_enabled`).

## Привязка личного Telegram-аккаунта (`telegram_user_id`)

`telegram_user_id` — Telegram user id юзера (он же chat_id его личного чата
с ботом). Используется для **персональных уведомлений о проблемах интеграций**
(сейчас — об отзыве авторизации Twitch, см. ниже). Заполняется двумя путями:

1. **Приватный чат по deep-link** (stream/clips/stickers): при
   `chat_connected` с `chat_type == "private"` chat_id приватного чата =
   Telegram user id → пишем в `telegram_user_id`
   (`services/telegram_integration.py:handle_chat_connected`). Группы/каналы
   не заполняют поле (там chat_id — id чата, а не юзера). Payload приватного
   чата дополнительно несёт `username` (Telegram username юзера) → пишем в
   `telegram_username`; если поля нет (старый TG-сервис / юзер без username) —
   существующее значение не затираем.
2. **Telegram Login (OpenID Connect)**, core.telegram.org/bots/telegram-login:
   кнопка «Привязать Telegram» в разделе панели /panel/telegram →
   `GET /auth/telegram` (state + PKCE S256 в сессии) → oauth.telegram.org →
    `GET /auth/telegram/callback` → обмен code на `id_token` → валидация JWT
    (RS256/ES256 по JWKS, `iss`, `aud`, `exp`) → claim `id` (Telegram шлёт
    числом или числовой строкой — нормализуется к int) →
    `telegram_user_id`, claim `username` (фолбэк `preferred_username`) →
    `telegram_username`.

   **Важно:** у хоста основного сервиса (vds-msk) нет доступа к серверам
   Telegram, поэтому оба серверных запроса идут **релеем через TG-микросервис**
   (vds-ams): `POST {telegram_service_url}/api/oauth/token` (form-поля и
   Basic auth client_id:client_secret пробрасываются транзитом) и
   `GET /api/oauth/jwks` (JWKS для проверки подписи; кэш ключей — PyJWKClient,
   `_ProxiedJWKClient` в twitch-bot). Релей прибит к фиксированным URL
   oauth.telegram.org и ничего не логирует (в трафике токены и secret).
   При неудачном обмене — редирект `/panel/telegram?tg_link=failed` + тост в панели.

   Сервис: `services/telegram_oidc.py` (`TelegramLoginService`), роуты:
   `routers/web/telegram_routes.py`. Конфиг: `telegram_login_client_id`
   (числовой id бота, выдаёт @BotFather → Login Widget),
   `telegram_login_client_secret`;
   `telegram_service_url`/`telegram_service_api_key` — доступ к релею.
   `redirect_uri` отдельной настройкой не задаётся (env
   `TELEGRAM_LOGIN_REDIRECT_URL` больше не читается):
   `TelegramLoginService.redirect_uri()` = `BASE_URL` + путь роута
   (`TELEGRAM_CALLBACK_PATH`, та же константа в декораторе колбэка) → на проде
   `https://bot.quantum0.ru/auth/telegram/callback`. Адрес должен **точно**
   совпадать с одним из Allowed URLs бота в BotFather (Login Widget).
   Scope: `openid profile telegram:bot_access` (последний — разрешение боту
   писать юзеру в личку). Если client_id/secret не заданы — кнопка в панели
   скрыта, флоу отключён.
   Отвязка: `POST /api/user/telegram/unlink-account` (кнопка «Отвязать
   Telegram» в панели) — чистит `telegram_user_id` и `telegram_username`,
   привязки чатов не трогает.

## Уведомления при отзыве авторизации Twitch (EventSub revocation)

`services/eventsub/revocation.py:handle_revocation` после основной обработки
(отключение фич) fire-and-forget вызывает `notify_revocation(broadcaster_id,
sub_type)` (`spawn_logged_task` — сбой TG не влияет на 204-ответ Twitch):

- Один реальный отзыв порождает **несколько** revocation-callback'ов
  (chat.message + redemption.add + ...) → дедуп: атомарный (SET NX EX) Redis-ключ
  `revocation_notified:{user_id}`, TTL 24 ч (через `Cache.set_str_nx` с `fail_open=True`,
  фактический ключ в Redis — с префиксом `cache:`; при недоступном Redis дедуп пропускается:
  дубль уведомления допустим, потеря — нет).
- Сообщение уходит в личный чат: `telegram_user_id`; нет привязки — тихий выход.
- `request_id = revocation:{user_id}` (без `/`); результат доставки не
  обрабатывается (`handle_telegram_result` его игнорирует — message_id
  не сохраняется).
- Тексты по типу подписки: `channel.chat.message` → «Чат-бот отключён: …»,
  `channel.channel_points_custom_reward_redemption.add` → «Награды отключены: …»,
  прочие (stream.*, raid, follow, `user.authorization.revoke`) → «Twitch-интеграция
  отключена: …». Во всех — «Twitch отозвал авторизацию. Переавторизуйтесь на
  bot.quantum0.ru».
- Стрим-типы (`stream.online`/`stream.offline`): дополнительно снимается тогл
  `stream_notification_enabled` (переиспользуется публичная
  `telegram_integration.disable_stream_notification`) — **до** guard'а привязки, чтобы сброс
  работал и без личной привязки TG. Привязка стрим-чата не очищается
  (TG-сторона жива): после переавторизации достаточно включить тогл обратно.
- Все ошибки внутри `notify_revocation` логируются и глушатся.
- Исключение — подписка «на все награды» оверлея «Вода» (без `reward_id` в
  условии, `docs/overlays.md`): это не фича стримера. Её revocation ничего не
  отключает и TG-уведомления не шлёт — пока оверлей открыт, подписку пересоздаёт
  `services/reward_eventsub.py:on_revoked`.

## Авто-фикс «автоматически выполнять» у наград (reward autofulfill)

`TwitchResourceNotFound` в `RedemptionActions.cancel` / `.fulfill`
(`services/eventsub/rewards/base.py`) означает, что redemption уже закрыт на стороне
Twitch. Две причины: юзер включил у награды «автоматически выполнять»
(`should_redemptions_skip_request_queue` — бот тогда не может ни подтверждать,
ни возвращать баллы), либо гонка дублей вебхука (бот сам закрыл redemption по
первой доставке). Обработчики fire-and-forget вызывают
`notify_autofulfill(user, reward_id)`:

1. `fix_reward_autofulfill` (`twitch/client/twitch.py`) читает фактический флаг
   награды и, если он включён, **выключает его сам** (`update_custom_reward`,
   только этот флаг). `False` (уже выключен / награда удалена) — тихий выход:
   это гонка дублей вебхука, уведомлять и чинить нечего. Фикс выполняется и без
   личной привязки TG.
2. Уведомление в личный чат (`telegram_user_id`): «…бот не мог подтверждать и
   возвращать баллы… Мы выключили эту галочку сами…». Дедуп — атомарный
   Redis-ключ `reward_autofulfill_notified:{twitch_id}:{reward_id}` (TTL 24 ч,
   `Cache.set_str_nx` с `fail_open=True` — при недоступном Redis уведомление всё равно
   уходит); нет привязки — только фикс, без сообщения.
   `request_id = reward_autofulfill:{twitch_id}` — результат доставки
   не обрабатывается.

Ошибки логируются и глушатся (не ломают обработку redemption).

## Целевая модель поведения

Термин «**подтверждённое окончание**» — стрим офлайн по EventSub И проверка
`GET /helix/streams` через W минут это подтвердила.

### Событие `stream.offline` (любые настройки)

Ничего не отправляет и не удаляет. Только ставит отложенную джобу:

- APScheduler date-джоба `stream_offline_deferred:{user_id}`, SQL jobstore
  (переживает рестарт приложения), `run_date = now + W`,
  `replace_existing=True` (серия падений перезапускает таймер),
  `misfire_grace_time=None` (исполнить даже с опозданием).
- В kwargs джобы уходит `offline_at` — момент события (ISO): от него считается
  `{length}`. Серия падений ставит новый момент вместе с новым таймером.
- `last_stream_message_id` и `last_stream_meta` **не** чистятся — они нужны джобе.

### Событие `stream.online`

1. Пытаемся отменить джобу `stream_offline_deferred:{user_id}`
   (try/except JobLookupError):
   - **Отменили** → это перезапуск < W, офлайн не «настоящий»:
     - `silent` / `edit` → **тишина**. Пост «начало стрима» остаётся
       единственным сообщением, ничего не удаляем и не редактируем, пока не
       будет реального окончания. Данные стрима (`last_stream_meta`) не
       перезаписываются — длительность считается от первого старта.
     - `notify` → **сразу** отправить сообщение о перезапуске (restart-шаблон)
       и записать Redis-ключ CD с TTL = W. Если ключ ещё активен — молчим
       (анти-спам: не чаще одного сообщения о рестарте за W).
   - **Не отменили** (джобы не было) → новый стрим (> W или первый):
     обычный пост «начало стрима» с кнопками-ссылками из `stream_buttons`,
     `message_id` сохраняется в `last_stream_message_id` через `telegram/result`;
     вместе с постом в `last_stream_meta` записываются данные стрима для текста
     об окончании.

### Отложенная джоба (через W после offline)

1. Перечитать настройки; выключены/чат отвязан → выйти.
2. `GET /helix/streams`: стрим **онлайн** → тихо выйти (гонка «offline пришёл
   позже online» / потерянное событие online). Если API недоступен (статус
   неизвестен) → перезапланироваться на 2 мин, всего до 3 попыток (`offline_at`
   переносится как есть).
3. Стрим **офлайн** → подтверждённое окончание, выполнить
   `stream_offline_behavior`:
   - `delete` → удалить пост «начало стрима» (`last_stream_message_id`);
   - `message` → отправить «Завершён» новым сообщением с кнопками из
     `stream_offline_buttons` (`request_id = stream_offline:{user_id}`);
   - `edit` → тем же текстом и кнопками отредактировать пост «начало стрима»
     (тот же `request_id`). Кнопки передаются всегда списком, пустой — убрать:
     Bot API не гарантирует сохранение кнопок при редактировании без `reply_markup`.
     Telegram не дал отредактировать (пост удалили вручную) — TG-сервис отправляет
     тот же текст отдельным сообщением (`fallback_message_text`), с теми же кнопками.
     «message is not modified» (текст и кнопки уже такие) — успех без fallback;
   - `keep` → ничего.
4. Без поста о начале (`last_stream_message_id` пуст: пост не отправлялся или уже
   отредактирован) `delete` и `edit` ничего не делают.
5. Обнулить `last_stream_message_id` и `last_stream_meta` (offline-id заполняет
   колбэк доставки «Завершён»). Очистка условная, по времени старта прочитанного
   стрима: если за время джобы начался новый стрим и записал свои данные (перезапуск
   на границе W), они остаются.

Шаблон и кнопки об окончании — одни на `message` и `edit`: значение колонок
`stream_offline_message_template` и `stream_offline_buttons`, значения
плейсхолдеров — «Текст об окончании» выше.

### Пример таймлайна (notify, offline=message)

| Время | Событие | Что в TG |
|---|---|---|
| 15:00 | стрим начался | пост «🔴 начинает стрим» |
| 16:00 | упал | — (джоба на 16:15) |
| 16:01 | поднялся | «🟠 упал, но был перезапущен» + CD до 16:16 |
| 16:02 | упал | — (джоба перезаписана) |
| 16:03 | поднялся | — (CD активен) |
| 16:30 | упал | — (джоба на 16:45) |
| 16:35 | поднялся | «🟠 упал, но был перезапущен» (CD истёк) |
| 17:00 | завершился | — (джоба на 17:15) |
| 17:15 | джоба: офлайн подтверждён | «Стрим <название> завершён. / Длительность: 2ч 0м.» — новым сообщением или вместо поста о начале, по настройке; 2ч — от первого старта в 15:00, простои внутри окна не вычитаются |

Следствие дебаунса: «Завершён»/удаление/редактирование поста приходят с задержкой W
после фактического конца — осознанно принятое решение.

## Кейсы падения и пограничные ситуации

| Кейс | Поведение |
|---|---|
| Обычный стрим: начало → конец | Пост «начало» → через W подтверждение → offline-действие |
| Рестарт < W, режим silent/edit | Тишина; в чате остаётся только пост «начало стрима» |
| Рестарт < W, режим notify | Сообщение о рестарте, не чаще 1 за W (Redis-CD) |
| Серия падений/рестартов | Каждое новое падение перезаписывает джобу (+W); notify-CD глушит повторы |
| Рестарт > W | Джоба уже исполнена → это **новый стрим**: обычный пост «начало» (+ «Завершён» остаётся, если был) |
| Гонка: Twitch прислал offline **позже** нового online | Джоба через W проверит Get Streams → стрим онлайн → тихо выйти, пост не трогаем |
| Событие online потерялось при возврате | Джоба увидит «онлайн» в Get Streams → тихо выйти; сообщение не дублируется |
| Рестарт приложения бота | Джобы в SQL jobstore сохраняются; Redis-CD и TTL переживают рестарт |
| Redis недоступен | CD не проверится — возможен редкий дубль notify-сообщения; джобы не зависят от Redis |
| Get Streams недоступен в момент срабатывания джобы | До 3 проверок с интервалом 2 мин; после — окончание не применяется (error в лог), деструктивных действий нет |
| Настройки выключили / чат отвязали во время pending | Джоба при исполнении видит выключенные настройки и выходит |
| Twitch не прислал offline вовсе | Окончание не детектится (как раньше); пост «начало» остаётся висеть |
| `edit`: пост о начале удалили вручную | Редактирование не удаётся — TG-сервис шлёт текст об окончании отдельным сообщением с теми же кнопками |
| `edit`/`delete`: поста о начале нет (не отправился, уже отредактирован) | Ничего не делается; `message` в той же ситуации отправляет сообщение |
| Пост о начале не отправлялся (стрим шёл до включения уведомлений) | Данных стрима нет: `{title}` → ник стримера, `{length}` → «—» |
| Get Streams в момент online ещё не видел стрим | Название и категория сохранены пустыми: `{title}` → ник стримера, `{category}` → пусто; длительность считается — она от `started_at` события |
| Telegram Login: oauth.telegram.org отвечает `redirect_uri required` | `redirect_uri` отсутствует или не совпадает с Allowed URLs бота (BotFather → Login Widget) — проверять `BASE_URL`. Одинаково отвечает и на незарегистрированный, и на пропущенный параметр |

## Redis-ключи

| Ключ | TTL | Назначение |
|---|---|---|
| `telegram:restart_notify_cd:{user_id}` | W | CD сообщений о рестарте (режим notify): наличие = недавно писали, молчим |
| `revocation_notified:{user_id}` | 24 ч | Дедуп TG-уведомлений об отзыве авторизации Twitch (один отзыв = несколько callback'ов); `user_id` — twitch_id |
| `reward_autofulfill_notified:{user_id}:{reward_id}` | 24 ч | Дедуп TG-уведомлений об авто-фиксе «автоматически выполнять» у награды; `user_id` — twitch_id |
| `telegram:stream_restart:{user_id}` | W | Рестарт-маркер **старой модели** (до имплементации дебаунса). В целевой модели упраздняется — удалить при реализации |

Ключи `revocation_notified:*` и `reward_autofulfill_notified:*` пишутся через
`Cache` (`services/cache.py`) — в Redis хранятся с префиксом `cache:`.

Другие части интеграции (pending deep-link подключения чатов и т.п.) живут в
памяти процесса twibot-tg, не в Redis.

## Таблицы БД

| Таблица | Использование |
|---|---|
| `telegram_settings` | Все настройки и привязки чатов, `last_stream_message_id`, `last_stream_offline_message_id`, `last_stream_meta` (данные стрима для текста об окончании), `telegram_user_id` + `telegram_username` (личный TG-аккаунт, см. выше) |
| `clip_deliveries` | Журнал доставок клипов и ярких моментов: очередь на повтор и данные страницы «История загрузки клипов» (`clips.md`) |
| `twitch_bot_users` | Связка user_id ↔ twitch_id (для EventSub-условий и Get Streams) |
| `apscheduler_jobs` | SQL jobstore APScheduler, в т.ч. джобы `stream_offline_deferred:{user_id}` |

## MQTT-топики

Публикация обоими сервисами идёт с префиксом `twibot/`. twitch-bot подписан на
`telegram/result/+`, `telegram/chat_connected`, `telegram/chat_disconnected`
(QoS 1); twibot-tg — на `twibot/telegram/+` (QoS 1, persistent-сессия на 7
суток: брокер копит команды, пока сервис лежит).

QoS по командам: клипы и яркие моменты публикуются с QoS 1 (ждём PUBACK,
без него строка журнала останется в очереди), остальные команды — QoS 0
(как раньше). Результаты twibot-tg публикует с QoS 1.

Всё, что twitch-bot отправляет в `telegram/*`, идёт через один шлюз —
`services/telegram_gateway.py` (`TelegramGateway`, провайдер
`Container.telegram_gateway`): `send_message` / `send_photo` / `send_document` /
`delete_message` / `edit_message` собирают payload с ключами как в таблице ниже (у
`send_message` — `inline_buttons`: ключ появляется в payload только с непустым списком
кнопок; у `edit_message` — когда список задан, в том числе пустой: `[]` — убрать кнопки,
`None` — не трогать),
`publish(request,
qos=0)` отдаёт готовую модель `schemas/telegram.py` (топик — по её типу; так
публикуют клипы, с `qos=1`). Без MQTT-клиента шлюз логирует warning и возвращает
`False` — команда теряется, вызывающий продолжает работу. Изменение ключей или
топиков — синхронно в обоих репозиториях (контракт закреплён
`tests/unit/test_telegram_gateway.py`).

### twitch-bot → twibot-tg (команды, JSON по схемам `schemas/telegram.py`)

Опциональные поля `send_message`/`send_video`: `parse_mode` (`HTML` — текст
считается разметкой, twitch-bot экранирует всё, что пришло из Twitch),
`inline_buttons` (до 8 штук: `text` ≤64, `url` ≤255 — кнопки под постом),
`idempotent` (для `request_id` с повторами: уже выполненная команда не постит
второй раз, а возвращает сохранённый результат); у `send_video` ещё
`source_url` — ссылка на клип: fallback, если видео не доставить, и кнопка.
Все значения по умолчанию сохраняют старое поведение.

| Топик | Payload | Для чего |
|---|---|---|
| `telegram/send_message` | `SendMessageRequest` | Посты «начало» (с `inline_buttons` из `stream_buttons`), «Завершён» при offline-`message` (с `inline_buttons` из `stream_offline_buttons`), «перезапущен»; яркие моменты и клипы-ссылки (с `parse_mode`/`inline_buttons`) |
| `telegram/send_photo` | `SendPhotoRequest` | AI-стикеры (TG-сервис сам скачивает файл по URL) |
| `telegram/send_video` | `SendVideoRequest` | Клипы (режим video; при любой ошибке видео TG-сервис шлёт тот же пост ссылкой) |
| `telegram/send_document` | `SendDocumentRequest` | Стикеры/клипы документом |
| `telegram/delete_message` | `DeleteMessageRequest` | offline-`delete` |
| `telegram/edit_message` | `EditMessageRequest` (+ `fallback_message_text`, `inline_buttons`) | offline-`edit`: пост о начале заменяется на текст об окончании; `inline_buttons`: `None` — клавиатуру не трогать, `[]` — убрать кнопки, список — поставить свои. Не удалось отредактировать — TG-сервис шлёт fallback как новое сообщение с теми же кнопками и превью ссылок; «message is not modified» — успех без fallback |
| `telegram/leave_chat` | `LeaveChatRequest` | Отвязка чата (бот покидает чат) |

### twibot-tg → twitch-bot (события и результаты)

| Топик | Payload | Для чего |
|---|---|---|
| `telegram/result/{request_id}` | `SendResult` (`request_id`, `success`, `message_id`, `error`, `message_link`?) | Результат любой отправки; `handle_telegram_result` сохраняет message_id в БД. `message_link` (`t.me/<username>/<id>` или `t.me/c/<id>/<id>`) заполняется для сообщений и видео — ссылка на пост в истории клипов |
| `telegram/chat_connected` | `{user_id, scope, chat_id, chat_type, chat_title, username?}` | Привязка чата (scope: stream/clips/stickers); создаёт EventSub-подписки; `username` — только для приватных чатов (Telegram username юзера) |
| `telegram/chat_disconnected` | `{user_id, scope, chat_id}` | Бота кикнули/он ушёл: очистка привязки, снятие EventSub |

### Конвенция request_id

- `stream_online:{user_id}` — пост «начало стрима» → `last_stream_message_id`;
- `stream_offline:{user_id}` — «Завершён» (отдельным сообщением, редактированием поста
  о начале или fallback-сообщением) → `last_stream_offline_message_id`;
- `revocation:{user_id}` — TG-уведомление об отзыве авторизации Twitch
  (`user_id` — twitch_id); результат доставки не обрабатывается;
- `reward_autofulfill:{user_id}` — TG-уведомление об авто-фиксе «автоматически
  выполнять» у награды (`user_id` — twitch_id); результат доставки
  не обрабатывается;
- `sticker:{user_id}:{sticker_id}` — AI-стикеры;
- `clip:{delivery_id}` — клип/яркий момент: `delivery_id` — id строки журнала
  `clip_deliveries`; `handle_telegram_result` применяет результат к журналу
  (успех/пауза повтора, `clips.md`);
- `uuid4` — прочие одиночные команды без сохранения id (delete и т.п.).

Значения не содержат `/` — request_id безопасен как один уровень топика
`telegram/result/{request_id}`.

## Подключение EventSub и сверка

`stream.online` / `stream.offline` создаются при включении тогла (есть чат) и
при `chat_connected` (тогл уже включён). Раз в час
`reconcile_stream_subscriptions` пересоздаёт слетевшие подписки; при неудаче
снимает `stream_notification_enabled`, чтобы юзер видел неработающий тогл.
При отвязке stream-чата — подписки снимаются, тоглы, message_id и данные стрима
(`last_stream_meta`) сбрасываются.
