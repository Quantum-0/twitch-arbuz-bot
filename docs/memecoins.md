# Мемкоины Memealerts (награда за баллы канала)

> Справочник по интеграции Memealerts. При изменении поведения — обнови этот
> файл в том же коммите. Описание внешнего API Memealerts — `docs/memealerts-api.md`.

Зритель выкупает награду канала «Получить мемкоины», указав в вводе награды свой
ник/ID на memealerts.com → бот начисляет `coins_for_reward` мемкоинов саппортеру
стримера через API Memealerts от имени стримера.

## Подключение (панель /panel/memealerts)

- **OAuth v2**: per-user токены Memealerts, шифрованы в `memealerts_settings`;
  авто-refresh (`MemealertsOAuthService`, `services/memes_v2.py`: Redis-лок на
  юзера, ретраи, cron */3ч).
- **Награда** создаётся/подписывается из панели: `memealerts_reward` (reward_id),
  стоимость награды, `coins_for_reward` — сколько мемкоинов начислять.
- **Кастомные склонения** названия валюты канала: поля `ma_*` (авто-склонения
  Memealerts) vs `*_override` (ручные) — для сообщений в чат.
- **История пополнений**: таблица `memealerts_deposits` + таблица в панели
  (`GET /api/user/memealerts/deposits`).
- Команда `!мемалёртс` — ссылка на страницу Memealerts стримера (только при
  подключённой интеграции).

## Обработка выкупа награды (`services/eventsub/rewards/memealerts.py:MemealertsReward`)

1. Бан-гейт по фиче `memecoins` (см. `docs/bans.md`) → отмена redemption
   (возврат баллов) + сообщение зрителю.
2. Дедуп: insert-on-conflict в `memealerts_deposits` по UNIQUE `redemption_id`
   (статус `pending`) — повторные доставки вебхука не начисляют дважды.
3. Поиск саппортера стримера: по 24-hex ID из ввода → в кэше БД
   (`memealerts_supporters`) → перебор саппортеров стримера (API).
4. Начисление `give_bonus` от имени стримера → `fulfill` redemption; при ошибке →
   `cancel` redemption (возврат баллов зрителю).
5. Финальный статус в `memealerts_deposits`: `succeeded` / `failed` + код ошибки
   (не саппортер, не найден, токен истёк…). Сообщение в чат с правильным
   склонением валюты.

Ошибки Memealerts описаны таблицей `MemealertsReward._FAILURES` «исключение → (код
истории, лог, ответ в чат)», проверяется сверху вниз, как каскад `except`; всё
остальное — ветка «непредвиденная ошибка» (`unexpected`, при недоступном API —
`ma_unavailable`, error-лог с трейсбеком). Исход `succeeded` не перезабивается
сбоями после начисления (fulfill, сообщение в чат): история отражает факт
начисления. Маркер и исход пишет `services/eventsub/rewards/deposits.py`. Бан-гейт,
отмена/подтверждение выкупа и общий контракт ошибок — в диспетчере наград
(`services/eventsub/rewards/base.py`, `docs/architecture.md`).

## Награда без OAuth-токена

Интеграция работает только через OAuth — ручная по личному токену (v1, pip-пакет
`memealerts`) удалена; исключения Memealerts и `UserID` объявлены локально
(`exceptions.py`, `schemas/memealerts.py`).

Если у стримера настроена награда, но OAuth-токена нет (`access_token` пуст — не
подключал, либо токен отозван и удалён), при выкупе:

1. `get_token_of_user` бросает `MANoToken` → сообщение в чат «Интеграция с
   Memealerts отключена. Стример, зайди на сайт бота и переподключи интеграцию».
2. Выкуп отменяется (возврат баллов), в историю пишется `failed/token_invalid`.
3. Награда деактивируется на Twitch (`RedemptionActions.disable_reward`,
   `is_enabled=False`) — зрители больше не могут её выкупить.

Стример может включить награду вручную — первый же выкуп повторит всё то же, пока
он не переподключит интеграцию на `/panel/memealerts` (OAuth-callback включает
награду обратно). Триггер — только отсутствие токена: остальные ошибки
авторизации (`MAInvalidTokenError`, `MAInvalidScopeError`, `MATokenExpiredError`)
награду не трогают — отозванный токен удаляется сам, и следующий выкуп уже
попадёт сюда. Сбой деактивации логируется (error, трейсбек) и не ломает обработку:
выкуп уже отменён, следующий выкуп повторит попытку.

Ключевые файлы: `services/memes_v2.py`, `services/eventsub/rewards/memealerts.py`,
`routers/api/user/memealerts.py`, `routers/web/memealerts_routes.py`,
`database/models.py` (MemealertsSettings, MemealertsSupporter, MemealertsDeposit).
