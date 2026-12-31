# twitch-bot (bot.quantum0.ru)

Сервис для русскоязычных стримеров Twitch: чат-бот, обмен баллов канала на мемкоины
Memealerts, ИИ-стикеры, TTS, интерактивные оверлеи для OBS и Telegram-уведомления.
Бот работает от аккаунта Quantum075Bot.

Стек: Python 3.11, FastAPI, PostgreSQL (asyncpg + SQLAlchemy 2.x async), Redis,
MQTT/EMQX, APScheduler, Jinja2 + Vanilla JS. Менеджер зависимостей — Poetry.

## Ключевые возможности

Подробное описание каждой фичи — в `docs/<фича>.md` (обзор документации — ниже).

- **Чат-бот** — ~35 интерактивных команд в пяти категориях (взаимодействия
  между чаттерсами, ссылки, рандомайзеры, другое, Riot Games), кулдауны,
  запоминаемые результаты, авто-шаутаут на рейдах, ответы на «что за игра» и смена
  категории канала (по игре в Riot или Steam) — [docs/chatbot.md](docs/chatbot.md).
- **Riot Games** (закрытая бета) — привязка Riot-аккаунта (Riot ID или вход через
  Riot), команды `!ранг` `!тег` `!матч` `!катки` `!чемпионы` `!последняя`, ответы на
  «с кем играешь?» и «кого мейнишь?» — [docs/riot.md](docs/riot.md), справочник API
  и политика Riot — [docs/riot-api.md](docs/riot-api.md). Кто разворачивает бота сам,
  регистрирует у Riot свой продукт и использует свой ключ.
- **Мемкоины Memealerts** — зритель выкупает награду баллами канала, бот
  начисляет мемкоины саппортеру через API Memealerts —
  [docs/memecoins.md](docs/memecoins.md).
- **ИИ-стикеры** — генерация стикеров по награде (gpt-image), референсы
  персонажей стримеров, галереи — [docs/ai-stickers.md](docs/ai-stickers.md).
- **TTS** (бета) — озвучка чата по награде и триггерам, матрица разрешений,
  модерация текста — [docs/tts.md](docs/tts.md).
- **Оверлеи OBS** — 10+ оверлеев (звёздочка с Heat-кликами — звёздочка, шарик,
  сердечко или своя картинка для бустеров Boosty, салют, «Найди пару», словотрон,
  яндекс-музыка и др.; приватный «Вода» — по выкупу награды экран заливает вода),
  события по SSE — [docs/overlays.md](docs/overlays.md).
- **Telegram-интеграция** — уведомления о стриме (вид сообщения можно проверить
  тестовым событием прямо из панели), автозагрузка стикеров, привязка личного
  Telegram — [docs/telegram.md](docs/telegram.md).
- **Клипы и яркие моменты в Telegram** — автозагрузка в канал/чат с журналом
  доставок и повторами (QoS 1), пост с автором, каналом, категорией и кнопками,
  выбор горизонтального/вертикального видео, страница «История загрузки клипов»;
  автозагрузка — для подписчиков Boosty, история — всем —
  [docs/clips.md](docs/clips.md).
- **Система банов** — модерация зрителей по фичам (чат/награды/TTS/сайт),
  канальные и глобальные баны — [docs/bans.md](docs/bans.md).
- **Баланс** — внутренняя валюта стримера для ИИ-фич, история операций —
  [docs/balance.md](docs/balance.md).
- **Социальные фичи** — профиль стримера, лайки, каталог `/streamers` с
  фильтрами и нечётким поиском — [docs/social.md](docs/social.md).
- **Ачивки** — достижения стримеров за действия на сайте и в Twitch,
  условия скрыты, панель на профиле — [docs/achievements.md](docs/achievements.md).
- **Трусы 2.0** — розыгрыш трусов с персональными видами, журналом всех
  передач, командами статистики, веб-рейтингами `/pants` и коллекциями
  чаттеров с генерируемыми картинками трусов `/pants/collection` —
  [docs/pants.md](docs/pants.md).
- **Twitch-расширение** — интерактивная «визуальная новелла» о сервисе —
  [docs/extension.md](docs/extension.md).
- **Согласия (ФЗ-152)** — юрдокументы, cookie-баннер, гейтинг Яндекс.Метрики —
  [docs/consent.md](docs/consent.md).
- **Boosty** — ручной реестр тех, кто поддерживает сервис на Boosty (API у Boosty нет):
  ник на Boosty, независимые флаги «Подписан» и «Бандл „Вода“», страница `/admin/boosters`
  с тумблерами, поиском и сверкой по кабинету — [docs/boosty.md](docs/boosty.md).
- **Мониторинг** — статистика сервиса `/stats`, карта потоков `/flowviz`,
  метрики хоста `/server` — [docs/monitoring.md](docs/monitoring.md).
- **Redis** — какие ключи для чего и сколько живут, сброс кэша и стейта по группам
  из `/admin` — [docs/redis.md](docs/redis.md).
- **SEO** — `robots.txt`, `sitemap.xml` со страницами трусов, Schema.org-разметка
  (хлебные крошки, FAQPage) и FAQ с разделами «Как подключить команды», «Как настроить
  чат-бота» и «Трусы на Твиче» — [docs/seo.md](docs/seo.md).

Устройство приложения (компоненты, жизненный цикл, фоновые джобы) —
[docs/architecture.md](docs/architecture.md); прод-сервер и бэкапы —
[docs/infrastructure.md](docs/infrastructure.md).

## Схема обработки сообщений

События EventSub принимает этот же процесс. По умолчанию (флаги `direct_*` в
`config.AppSettings`) чат-сообщения, выкупы наград и рейды обрабатываются в нём
напрямую, а в MQTT публикуются копии для внешних подписчиков. Через брокер ходят
вебхук словотрона и всё общение с TG-микросервисом.

```mermaid
flowchart TD
    Twitch1 --"EventSub Webhook с chat.message"--> ESRoute
    Twitch1(["Twitch Server\n*присылает eventsub-webhook*"])
    ESRoute(["EventSub Route\n*проверка подписи, парсинг*"])
    ESRoute --"напрямую, фоновой задачей"--> ChatBot
    ChatBot(["Chat Bot Service\n*on_message*"])
    ChatBot --> CommandsManager --"Sends answer message"--> Twitch2
    CommandsManager(["Commands Manager\n*handles message, finds command, calls processing message, gets an answer*"])
    HandlersManager(["Handlers Manager\n*doing the same*"])
    Twitch2(["Twitch Server"])
    ChatBot --> HandlersManager --> Twitch2
    ESRoute --"публикация twitch/*"--> MQTT1(["MQTT Server\n*внешним подписчикам*"])
    MQTT1 --"slovotron/*, telegram/*"--> Handlers(["Обработчики сервиса\n*словотрон, twibot-tg*"])
```

## Структура проекта

```
main.py                  # FastAPI entry point, роутеры, lifespan
container.py             # DI-контейнер и wiring_config
container_runtime.py     # get_container/set_container: доступ к контейнеру вне роутеров
dependencies.py          # get_db, lifespan
database/models.py       # SQLAlchemy-модели
routers/
    routers.py           # сборка api_router и user_router
    web/                 # HTML-страницы и оверлеи
    api/                 # JSON-API (user_api, extension, eventsub, slovotron, user/*)
services/                # бизнес-логика (cache, mqtt, eventsub/, telegram_gateway, statistics, sse_manager, ...)
twitch/chat/             # чат-бот (bot.py, command_manager.py, commands/, handlers/)
schemas/                 # Pydantic-схемы
utils/                   # хелперы (streamers, streamers_sort, overlays, enums)
templates/               # Jinja2-шаблоны
static/                  # CSS, JS (streamers.js, stats.js, heat-ws.js, ui/)
```

## Разработка

```bash
poetry install                              # зависимости
poetry run uvicorn main:app --reload        # дев-сервер
poetry run pytest                           # тесты (unit + front; e2e — маркер e2e)
poetry run ruff check . && poetry run mypy  # линтер и типы
```

Правила работы с репозиторием (запреты, тесты, готчи, миграции БД) —
[AGENTS.md](AGENTS.md). История изменений — [CHANGELOG.md](CHANGELOG.md).
