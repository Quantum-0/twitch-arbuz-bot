# Инфраструктура (прод-сервер vds-msk)

> Операционная справка по проду. При изменениях инфраструктуры — обнови этот файл.

Подключение к серверу — только по явному разрешению пользователя; редактировать
что-либо на сервере запрещено (правила — AGENTS.md «Запреты»). Сервер — прод.

## Приложение

Репозиторий и compose — в `~/twitch-arbuz-bot` на vds-msk (контейнер
`twitch-arbuz-bot-app-1`); деплой выполняет пользователь: `git pull` →
`docker compose up -d --build`. Код попадает на прод только из образа: рестарт или
`up -d` без `--build` оставляет старый код.
Перед любой миграцией БД на сервере — бэкап (см. ниже).

## Обратный прокси (nginx-proxy-manager)

Сайт опубликован через nginx-proxy-manager (контейнер `nginx-proxy-manager`).
Прокси передаёт приложению `Host` публичного имени и `X-Forwarded-Proto`; `X-Forwarded-Host`
он не ставит — от клиента этот заголовок дойдёт нетронутым. Поэтому «свой» origin запроса —
тот, чей хост совпадает с `Host` (`SessionCrossSiteGuardMiddleware`, `docs/auth.md`), а
`request.base_url` внутри приложения — публичный адрес сайта.

## Jaeger (трейсы)

- Compose в `~/jaeger/` (config `jaeger-config.yml`); приложение шлёт трейсы на
  `jaeger:4317` (`config.otel_endpoint`). Семплирование — env
  `OTEL_TRACES_SAMPLE_PERCENT` (проценты, по умолчанию 100; прод — 33).
- Хранилище in-memory с кольцевым буфером `max_traces: 20000` — лимит подобран под
  memory-лимит; глубокой истории трейсов нет. 2026-11-14–19 кольцо на 40000 трейсов
  при 100% семплировании уходило в GC-трэш: jaeger вставал в свой CPU-кап 0.5 ядра
  (+8% нагрузки хоста), лечилось рестартом + снижением max_traces/семплирования.
- Healthcheck: `wget http://127.0.0.1:13133/status` (важно: путь `/status`, не `/`).
- Шум OTel в GlitchTip: логгер `opentelemetry.exporter.otlp.proto.grpc.exporter`
  заглушен уровнем CRITICAL (`utils/logging_conf.py`) — `propagate=False` не
  спасает, т.к. sentry-sdk ≥2.x перехватывает логи monkeypatch'ем
  `logging.Logger.callHandlers`.

## Бэкапы

- Все бэкапы на сервере в `~/backup` (структура, команды, восстановление —
  `~/backup/README.md`).
- Ежедневный `pg_dump` БД `twitch_bot` — systemd-таймер `pg-backup.timer`
  (04:30 МСК + jitter, ротация 14 дней, логи `journalctl -u pg-backup.service`).
- **Перед любой миграцией на сервере** — из корня репо на сервере:
  `./backup-before-migrate.sh <лейбл>` (дамп `twitch_bot_pre-mig_*` не ротируется;
  откат — `pg_restore --clean --if-exists`).
- Офсайт-копии нет: бэкапы защищают от кривых миграций, но не от потери диска.

## MQTT-брокер EMQX и его сертификат

- Compose в `~/emqx/`. twitch-bot подключается к брокеру локально, без TLS; twibot-tg
  (другой сервер) — по TLS, сертификат проверяется.
- Сертификат выпускает и продлевает nginx-proxy-manager (Let's Encrypt, 90 дней,
  продление за 30 дней до конца). Сам EMQX его не продлевает: переносит таймер
  `emqx-cert-sync.timer` на хосте — ежедневно в 05:30 МСК запускает `~/emqx/sync-cert.sh`
  (сверка файлов → проверки сертификата → подмена → `docker restart emqx` → ожидание
  healthy → откат при сбое). На время рестарта (около 40 с) twitch-bot без MQTT.
- Логи: `/var/log/emqx-cert-sync.log`, `journalctl -u emqx-cert-sync.service`.
  Ручной запуск: `sudo ~/emqx/sync-cert.sh [--dry-run|--force]`.
- Полное описание и история инцидента 14.12.2026 (просроченный сертификат, сломанный
  hook в nginx-proxy-manager) — `~/emqx/README.md` на сервере.

## Разовые CLI-скрипты

### Перевыпуск токенов бота (`regenerate_bot_token.py`)

Открывает браузер для авторизации бота и записывает свежую пару в `.bot_tokens.env`
(права 0600, файл в `.gitignore`) строками `BOT_ACCESS_TOKEN` / `BOT_REFRESH_TOKEN`;
в stdout — только путь к файлу. Значения переносятся в `.env` вручную.

### Бэкфилл клипов в Telegram (`scripts/backfill_clips.py`)

Дозаписать в журнал доставок клипы/яркие моменты за период (например, моментов,
которые поллер пропустил из-за сбоя): перезапрашивает их за окно у Twitch Helix
и вставляет строки `clip_deliveries` (`docs/clips.md`). Сам ничего не отправляет
и к MQTT не подключается — записи подхватит поллер на проде в течение ~5 минут.
Повторный запуск безопасен: дубли отсекаются уникальностью журнала
`(user_id, kind, twitch_id)`. Курсоры `last_clip_date`/`last_highlight_date`
не трогает.

Скрипту нужны только БД и Twitch-токен, поэтому его можно запустить локально
с туннелем к прод-БД (без docker). Либо на VDS внутри работающего контейнера
(имя контейнера уточни через `docker ps`; docker cp кладёт скрипт в контейнер
без пересборки образа, при пересоздании контейнера копия пропадёт):

```bash
cd ~/twitch-arbuz-bot  # папка проекта на сервере
git pull

CONTAINER=$(docker ps -qf "name=app")  # контейнер приложения twitch-bot
docker cp scripts "$CONTAINER":/app/

# 1. Посмотреть, что запишется (dry-run: в БД не пишет):
docker exec -it "$CONTAINER" python -m scripts.backfill_clips \
    --login quantum075 --only-highlights --from 2026-11-17T00:00:00Z --dry-run

# 2. Боевой прогон (--to = момент, до которого поллер не работал):
docker exec -it "$CONTAINER" python -m scripts.backfill_clips \
    --login quantum075 --only-highlights --from 2026-11-17T00:00:00Z --to 2026-12-17T12:00:00Z
```

Вместо `--login` (можно несколько) — `--all` по всем, у кого включены клипы.
Ключи: `--from` (обязателен)/`--to` — окно по времени создания (ISO, UTC;
для моментов — по времени публикации), по умолчанию `--to` = сейчас;
`--include-highlights` — клипы и яркие моменты, `--only-highlights` — только
моменты (без этих ключей — только клипы).

Ограничение Twitch: Get Clips отдаёт не больше недели за запрос, поэтому окно
для клипов — не длиннее 7 дней; при более широком окне клипы после 7-го дня
молча не запросятся (режется на несколько запусков). Ярких моментов это
не касается.
