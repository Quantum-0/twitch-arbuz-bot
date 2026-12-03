# Riot Games API — справочник

Внешняя документация Riot Games API и политик разработчика, собранная для интеграции
«LoL / Valorant / TFT» (сервис — `docs/riot-service.md`, поведение фичи — `docs/riot.md`).

Проверено по официальным страницам Riot **30.11.2026**. Цитаты даны на языке оригинала,
чтобы их можно было найти поиском. Всё, что помечено «наблюдение», получено живыми
запросами на development-ключе или на портале разработчика; остальное взято из документации.

- [1. Ключи](#1-ключи)
- [2. Как получить ключ](#2-как-получить-ключ)
- [3. Требования Riot к продукту](#3-требования-riot-к-продукту)
- [4. Как делать запросы](#4-как-делать-запросы)
- [5. Справочник эндпоинтов](#5-справочник-эндпоинтов)
- [6. Статические данные](#6-статические-данные)
- [7. RSO — Riot Sign On](#7-rso--riot-sign-on)
- [8. Условия использования — кратко](#8-условия-использования--кратко)
- [9. Особенности и открытые вопросы](#9-особенности-и-открытые-вопросы)

---

## 1. Ключи

Ключ генерируется на портале разработчика — **https://developer.riotgames.com/** — после
входа через Riot-аккаунт. Ключ передаётся в заголовке `X-Riot-Token` каждого запроса.

Видов ключей три ([Getting Started](https://developer.riotgames.com/docs/portal)):

| | Development | Personal | Production |
|---|---|---|---|
| Для чего | «to tinker with the Riot Games API», прототип | «just the developer or a small private community» | «large communities or the Internet as a whole» |
| Лимиты | **20 запросов в секунду** и **100 запросов за 2 минуты** | 20 запросов в секунду и 100 запросов за 2 минуты | 500 запросов за 10 секунд и 30 000 за 10 минут |
| Срок действия | «deactivate every 24 hours» | в документации не указан | не указан |
| Регистрация продукта | создаётся при входе | нужна, без верификации сайта | нужна, с верификацией сайта и ревью |
| Доступные API | Standard APIs | Standard APIs, без Tournaments; VALORANT недоступен | Standard + Tournaments |
| Публичное использование | нельзя | нельзя, включая открытые альфа и бета | можно |

- Development-ключ создаётся автоматически при первом входе на портал. Каждые сутки его
  нужно сбрасывать вручную — поэтому для бота на сервере он не годится, только для отладки.
- Personal-ключ: «Personal keys require a detailed description of the product». Разрешённые
  сценарии перечислены прямо: «bots for streaming sites, boards, voice com servers, etc.».
  Ограничение то же: «You may not run your application for public consumption using a personal
  key, regardless of how long the approval process for your production key takes. Note that
  public consumption includes open alpha/beta tests.»
- Production-лимит можно поднять: «if the developer is in good standing, has demonstrated a
  strong community benefit, and has steadily outgrown the standard production limit».
- Лимиты считаются **на регион**: «with the above rate limit, you could make 20 requests every
  1 second to both the NA and EUW League of Legends endpoints simultaneously».

Для нашего сервиса: закрытая бета на personal-ключе (allowlist логинов), публичный запуск —
только после production-ключа. Заявки на personal-ключ поданы на LoL и TFT; риск по TFT —
в разделе 3.4 («Следствие для personal-ключа»).

## 2. Как получить ключ

Формы на портале видны только после входа, поэтому названия полей могут отличаться.
Порядок шагов и требования — из документации.

### 2.1 Personal-ключ

1. Войти на https://developer.riotgames.com/.
2. «click the Register Product button», выбрать личный проект.
3. Заполнить форму «New Product Application» (поля — с самой формы, наблюдение 30.11.2026):
   Product Name*, Product Description*, Product Group*, Product URL, Product Game Focus*.
4. Создать заявку на игру и получить ключ. Верификация сайта не требуется. По документации
   заявку после отправки смотрит Developer Relations («If everything is in order, we'll approve
   your product»); срок рассмотрения personal-заявок не указан — по наблюдению LoL-заявка
   одобрена сразу после отправки.

| Поле | Что указываем |
|---|---|
| Product Name* | по продукту на игру: `Quantum0's Bot (League of Legends)`, `Quantum0's Bot (Teamfight Tactics)` |
| Product Description* | готовый текст из раздела 2.3. Поле обрезает всё после **1500 знаков** |
| Product Group* | Default Group |
| Product URL | `https://bot.quantum0.ru` (необязательное) |
| Product Game Focus* | одна игра: «If your product supports multiple games, you should register your product once for each game» |

Personal-ключи есть для LoL и TFT. Для VALORANT их нет: «personal keys are not offered for
VALORANT … personal key applications requesting VALORANT access will not be approved». Заявки
поданы на LoL и на TFT; про TFT-фичи в списке неодобряемых сценариев и решение по этому поводу —
раздел 3.4.

### 2.2 Production-ключ

**Шаг 1. Подготовить сайт.** Сайт обязателен для всех, включая ботов: «We need to see a website
to understand what your app does, view your Terms of Service and Privacy Policy, and to make
sure your app is in a good state for a production key». На сайте должны быть рабочие сценарии
продукта, ToS и Privacy Policy, дисклеймер Riot (раздел 3).

**Шаг 2. Подать заявку — по одной на игру.** «To apply for a production key with an expanded
rate limit, click "Register Project" on your dashboard». Одна заявка покрывает одну игру:
«We're unable to assign multiple game API's to a single application/key». На продукт даётся
«up to four applications (one for each game we offer), plus one RSO client»;
«you may NOT have multiple applications to bypass rate limits». После одобрения заявки можно
связать: «we can tie these applications together so they can share data».

**Шаг 3. Верифицировать домен.** Инструкция — [How to Verify Site](https://developer.riotgames.com/how-to-verify-site.html):

1. Сохранить выданную строку в файл `riot.txt` — «Do not leave any space or additional text
   before or after the text string», без богатого текстового редактора.
2. Загрузить файл в корень сайта: `https://<домен>/riot.txt`, открыть публично.
3. В окне заявки нажать проверку. Сервис проверит наличие файла и совпадение строки.
4. «Remember to remove or hide the verification file from public access after the verification
   process is completed».

Без верификации заявку не рассматривают: «We are unable to process your application until you
get it into a verified state», «We have no alternative ways to prove your product ownership at
this time». Статус «unverified» означает, что файл выложен неправильно.

**Шаг 4. Дождаться ревью.** «Applications are typically reviewed weekly for the previous week.
However, due to overwhelming amounts of requests, sometimes the review process can take up to
three weeks». Результат приходит в app messages на портале. Вопросы — через Support Site;
ответ идёт до двух недель, и «submitting multiple messages may kick you to the back of the
queue». Срок зависит от проекта и региона: «can vary depending on your project and the
application's target region(s)».

**Шаг 5. Получить RSO-клиент.** «RSO Clients are only available for applications that have an
existing, approved production application ID. All newly approved production applications will
receive a link inviting them to apply for RSO access. If you already have an approved production
application but never received RSO instructions, feel free to send us a message in the app
notes». Один клиент на продукт, игры запрашиваются внутри него.

**Шаг 6. Настроить сервис.** Ключи и RSO-креденшелы — в переменные окружения `RIOT_*`
(`docs/riot-service.md`), после чего отключить ручной ввод Riot ID (`RIOT_MANUAL_LINK_ENABLED=false`)
и снять allowlist беты.

### 2.3 Что писать в заявке

- Язык заявки — английский: документация не требует перевода продукта, но ревьюер должен
  понять, что делает продукт, и прочитать ToS с Privacy Policy.
- Сценарий — словами из списков Riot (раздел 3.4): LoL и TFT — «Showing (self) player stats»,
  VALORANT — «Apps to assist live streaming, such as pulling player stats».
- Что смотрят: «Is the use case good and approved?» и «Does the developer show they will deliver
  on that use case?»; «Riot needs to see the user flow to understand what your intended player
  experience is». Достаточно «New app that is fully functional and testable by Riot» или
  «Prototype that is mostly testable by Riot».
- GitHub вместо сайта не принимают: «we are unable to accept Github repositories and source
  code in lieu of a functioning application/site». Ссылку на репозиторий можно приложить
  как дополнение.
- Открыть сайт ревьюеру: страница привязки аккаунта, примеры ответов команд, `/agreement`,
  `/privacy`, дисклеймер.

**Готовое описание для personal-ключа (LoL)** — вставляется в Product Description как есть
(1470 знаков при лимите 1500). Riot требует поддерживать описание в актуальном виде: «You must
make sure its description and metadata are kept up to date with the current version of your
product» ([docs/lol](https://developer.riotgames.com/docs/lol), Developer API Policy →
Registration) — при изменении Riot-фич правим и этот блок, и описание на портале.

```text
Quantum0's Bot is a free Twitch chat bot. For League of Legends the streamer links their own Riot account by entering their Riot ID on the site (ACCOUNT-V1 by-riot-id → PUUID); unlinking deletes the data. Viewers then ask in chat about the streamer's own play (showing (self) player stats); no other players can be looked up.

APIs used (for that PUUID only):
- LEAGUE-V4 entries/by-puuid — !rank: official tier, division, LP, wins/losses. No MMR/ELO is calculated.
- SPECTATOR-V5 active-games/by-summoner — !match: queue, elapsed time and champions of both teams — only what the streamer sees on screen (opponents only after game start); no nicknames, ranks, runes, spells.
- CHAMPION-MASTERY-V4 champion-masteries/by-puuid/top — !champions: top champions by mastery.
- MATCH-V5 matches/by-puuid/ids, matches/{matchId} — !recent (own last-6-hour matches by queue with wins) and !last (queue, win/loss, champion, KDA, duration); custom/practice/tutorial games are never shown.
"Who are you playing with?" names only teammates who linked their account to the bot.

Stored: only the streamer's PUUID, Riot ID and platform. Rank and match data (incl. other players') is only cached, max 6 hours. Riot disclaimer: in the site's Riot sections.
Terms: https://bot.quantum0.ru/agreement · Privacy: https://bot.quantum0.ru/privacy

Status: complete, not public — allowlist only (my channel + invited streamers); proof of concept before a production key request. Demo on request.
```

**Готовое описание для personal-ключа (TFT)** — 1487 знаков. Текущая игра в тексте указана
намеренно: пока `!матч` и категория канала её показывают, описание обязано совпадать с продуктом.

```text
Quantum0's Bot is a free Twitch chat bot; this application covers its Teamfight Tactics part (LoL approved separately). The streamer links their own Riot account by entering their Riot ID on the site (ACCOUNT-V1 by-riot-id → PUUID, region/by-game/tft); unlinking deletes the data. Viewers then ask in chat about the streamer's own play — showing (self) player stats. No other players can be looked up.

APIs used (for that PUUID only):
- TFT-LEAGUE-V1 by-puuid — !rank: official tier, division, LP per ranked queue, exactly as returned. No MMR/ELO is calculated.
- TFT-MATCH-V1 matches/by-puuid/ids, matches/{matchId} — !recent (own last-6-hour matches: count and top-4 finishes) and !last (queue and placement of the last finished game).
- SPECTATOR-TFT-V5 active-games/by-puuid — !match: queue name and elapsed time of the streamer's own current game; also drives the Twitch category helper.
Nothing about opponents or the lobby is shown: no players, comps, units, augments or advice. "Who are you playing with?" names nobody in TFT.

Stored: only the streamer's PUUID, Riot ID and platform. Rank, match and current-game data (incl. other players') is only cached, max 6 hours. Riot disclaimer: in the site's Riot sections.
Terms: https://bot.quantum0.ru/agreement · Privacy: https://bot.quantum0.ru/privacy

Status: complete, not public — allowlist only (my channel + invited streamers); proof of concept before a production key request (RSO linking planned with it). Demo on request.
```

## 3. Требования Riot к продукту

Источники: [General Policies](https://developer.riotgames.com/policies/general) (обновлены
29.05.2025), [Game Specific](https://developer.riotgames.com/policies/game-specific)
(21.08.2026), страницы игр, [API Terms](https://developer.riotgames.com/terms).

### 3.1 Регистрация и сопровождение

- «All products must be registered in, and audited by Riot Games through the Developer Portal».
- «Any new features or changes to a product must be audited through the product's page in the
  Developer Portal».
- «Products should use supported services from Riot Games for data ingestion».

### 3.2 Сайт и дисклеймер

- Работающий сайт с ToS и Privacy Policy (раздел 2.2, шаг 1).
- «You must post the following legal boilerplate to your product in a location that is readily
  visible to players»:

  > [Your product] isn't endorsed by Riot Games and doesn't reflect the views or opinions of
  > Riot Games or anyone officially involved in producing or managing Riot Games properties.
  > Riot Games, and all associated properties are trademarks or registered trademarks of
  > Riot Games, Inc.

### 3.3 Общие правила

- «Products cannot violate any laws».
- «Do not create or develop games utilizing Riot's Intellectual Property (IP)».
- «No cryptocurrencies, no blockchain».
- «No apps serving as a "data broker" between our API and another third-party company».
- «Products cannot closely resemble Riot's games or products in style or function».
- Разрешённые ассеты: Data Dragon, Press Kit, TFT Assets, LOR Assets. Логотипы из Press Kit —
  «limited to those cases where such use is inevitable to serve the core value of the product».
- «Products cannot de-anonymize players who cannot reasonably be identified from visible information».

Монетизация:

- «Your product cannot feature betting or gambling functionality».
- Монетизация разрешена только зарегистрированным продуктам со статусом Approved или Acknowledged.
- «You must have a free tier of access for players».
- Разрешено: «Subscriptions, donations, or crowdfunding», «Currencies that cannot be exchanged
  back into fiat».
- «You may not place advertisements in Riot properties».

Ключи:

- «Make sure that you are using SSL/HTTPS when accessing the APIs so that your API key is kept safe».
- «Do not include your API key in your code, especially if you plan on distributing a binary».
- «Do not use a Production API key to run multiple projects (one product per key)».
- Передача ключа внутри команды — через «group» на портале.

### 3.4 Сценарии по играм

| Игра | Personal-ключ | Production — разрешено | Production — запрещено |
|---|---|---|---|
| LoL | «Personal sites», «School projects», «Creating a proof of concept for a Production Key request» | Showing (self) player stats; tournaments; training tools со своей историей матчей; LFG; оверлеи со статикой; aggregate stats без конкретных игроков; официальные лестницы | win rates для Augments и Arena-предметов; «any game-session-specific information that would be previously unknown to the player»; приложения, решающие за игрока |
| TFT | То же | **С RSO:** Showing (self) player stats; tournaments; training tools; LFG; оверлеи со статикой. **Без RSO:** aggregate stats; официальные лестницы | «Scouting - tracking the champions opponents have on their boards»; «dynamic, real-time information»; обход skill test; решения за игрока |
| VALORANT | «Personal Key Applications are currently not supported» | С opt-in: Showing player stats; «Apps to assist live streaming, such as pulling player stats»; турниры; training tools; LFG. Без opt-in: aggregate stats; официальные лестницы | «Scouting, which is seeing an opponents stats before a match starts»; «Apps that are not public and are designed for personal use only»; оверлеи с real-time данными |

Следствие для personal-ключа: одобренные сценарии personal-ключей — только «Personal sites»,
«School projects», «Creating a proof of concept for Production Key request»
([docs/lol](https://developer.riotgames.com/docs/lol#game-policy),
[docs/tft](https://developer.riotgames.com/docs/tft#game-policy), Game Policy), на портале к ним
добавлены «bots for streaming sites, boards, voice com servers, etc.». LoL-часть бота подходит:
«Showing (self) player stats» — одобренный сценарий. Для TFT он указан только как «requiring RSO
integration», а RSO без production-ключа недоступен (раздел 7); текущая игра TFT — «Apps that
provide dynamic, real-time information» из списка неодобряемых. **Решение владельца:** заявка на
TFT подана на personal-ключ с честным описанием всего, включая текущую игру (раздел 2.3) —
закрытая бета, только собственные данные стримера, ничего о соперниках. Если Riot возразит или
перед production-заявкой: текущую игру TFT (`!матч`, категория канала) убираем, привязку
переводим на RSO.

Целостность игры (все игры):

- «Products cannot create alternatives for official skill ranking systems such as the ranked
  ladder. Prohibited alternatives include MMR or ELO calculators.»
- «Products must not use or incorporate information not present in the game client that would
  give players a competitive edge».
- «Products cannot identify or analyze players who are deliberately hidden by the game».

TFT отдельно: «Apps and Overlays during gameplay (including the loading screen) may not track
your opponent's champions/plays or predict their next plays», включая «A player/lobby's most
played champ/synergy/augment».

### 3.5 Согласие игрока и данные

- RSO: «This access is only available to developers with Production Level API Keys».
- VALORANT: «All VALORANT apps must request that users opt-in to sharing their personal data.
  This is done through Riot Sign On (RSO) using an RSO Client». Плюс «a disclaimer within your
  app that account linking makes player data public».
- LoL: «a player's custom match data may only be made available to them using RSO».
- Удаление данных: «When Riot Games receives a request from an end user to delete their personal
  data, we will be passing the request to all active developers by sharing a list of identifiers».
  При прекращении Terms — «delete all Game Information in Your possession».

### 3.6 Что это значит для нашего сервиса

Как требования выполнены в коде — `docs/riot.md`, раздел «Комплаенс». Кратко:

- Ранг показываем только официальный (tier, division, LP) — без расчётов MMR/ELO.
- `!матч` отдаёт режим, время и чемпионов; без рун, заклинаний, рангов и никнеймов; в TFT —
  только режим и время.
- Данные соперников в базу не пишутся; только PUUID и Riot ID самого стримера после привязки.
- Дисклеймер Riot — рядом с Riot-функциями: в секциях Riot на `/panel/other` и `/panel/chatbot`
  и под списком команд `/cmdlist` у каналов с Riot-командами (`docs/riot.md`, «Дисклеймер»).
  На остальных страницах сайта его нет. Riot Games упомянут в `/privacy` и `/agreement`.
- История кастомных игр, обучения и практики публично не показывается: «a player's custom match
  data may only be made available to them using RSO» — `!катки` и `!последняя` такие матчи
  пропускают.
- Riot-функции бесплатны.
- Отвязка аккаунта удаляет запись в `riot_accounts` (в том числе по запросу Riot).
- **Открытый вопрос:** запрет TFT «dynamic, real-time information». Ответы о текущей игре TFT
  (режим и время в `!матч`, категория канала) — про самого стримера и только то, что видно
  на его трансляции, но перед заявкой на TFT-ключ это стоит оговорить с Riot.

## 4. Как делать запросы

### 4.1 Маршрутизация

Хост выбирается по типу эндпоинта: платформенный (`<platform>.api.riotgames.com`) или
региональный (`<region>.api.riotgames.com`).

**Platform Routing Values** ([docs/lol](https://developer.riotgames.com/docs/lol)):

`br1`, `eun1`, `euw1`, `jp1`, `kr`, `la1`, `la2`, `na1`, `oc1`, `tr1`, `ru`, `ph2`, `sg2`, `th2`,
`tw2`, `vn2` → `https://<id>.api.riotgames.com`.

**Regional Routing Values**: `americas`, `asia`, `europe`, `sea`.

Какая платформа к какому региону ([match-v5](https://developer.riotgames.com/api-details/match-v5)):

> The AMERICAS routing value serves NA, BR, LAN and LAS. The ASIA routing value serves KR and JP.
> The EUROPE routing value serves EUNE, EUW, ME1, TR and RU. The SEA routing value serves OCE,
> SG2, TW2 and VN2.

- `account-v1` и `match-v5`/`tft-match-v1` — региональные. Для `account-v1`: «You can query for
  any account in any region. We recommend using the nearest cluster» — аккаунт ищется на любом
  кластере, но в документации перечислены три: americas, asia, europe. Поэтому поиск по всем
  четырём кластерам (europe → americas → asia → sea) корректен.
- Платформу аккаунта подсказывает `region/by-game` (раздел 5.1) — «Player active region».
- VALORANT: платформенные хосты `na`, `br`, `latam`, `eu`, `ap`, `kr`; шард аккаунта —
  `active-shards/by-game/val`.

### 4.2 Авторизация

```bash
curl -H "X-Riot-Token: $RIOT_API_KEY" \
    "https://europe.api.riotgames.com/riot/account/v1/accounts/by-riot-id/Sailor%20Saturn/RU1"
```

- Портал предлагает и query-параметр `api_key=`, но сам предупреждает: «Including an API key as
  a header param, avoids accidentally copy/pasting your API key in public». Ключ только в заголовке:
  URL попадает в логи и трейсы.
- Для RSO-эндпоинтов (`/accounts/me`, `/summoners/me`) — `Authorization: Bearer <access_token>`.
- `gameName` и `tagLine` в пути — с URL-кодированием (`Eat%20Me%20OwO`).

### 4.3 Лимиты

Заголовки ответа (наблюдение: приходят в нижнем регистре по HTTP/2; значения — personal/development-ключа):

| Заголовок | Пример | Смысл |
|---|---|---|
| `X-App-Rate-Limit` | `100:120,20:1` | Лимиты приложения: `число:окно-секунд` |
| `X-App-Rate-Limit-Count` | `5:120,1:1` | Сколько уже израсходовано в тех же окнах |
| `X-Method-Rate-Limit` | `20000:10,1200000:600` | Лимиты конкретного метода |
| `X-Method-Rate-Limit-Count` | `2:10,100:600` | Расход по методу |
| `Retry-After` | `1` | Только при 429: сколько секунд подождать |
| `X-Rate-Limit-Type` | — | Тип сработавшего лимита при 429 |

- «rate limits are enforced per region» — бакеты считаются на хост и общие для всех пользователей ключа.
- Лимит приложения общий для всех методов, лимит метода — отдельно. Превышение любого даёт 429.
- Нарушение политики лимитов ведёт к отключению: «Applications that are in violation of this
  policy may have their access disabled».

### 4.4 Ошибки

Коды: 400 (неверный запрос), 401 (неверный ключ), 403 (запрещено — неверный путь, недоступный
метод, заблокированный ключ), 404 (нет данных), 405, 415, 429 (лимит), 500, 502, 503, 504.

Тело ошибки приходит в двух форматах — парсер должен понимать оба (наблюдение):

```json
{"status": {"message": "Unknown apikey", "status_code": 401}}
```

```json
{"httpStatus": 404, "errorCode": "NOT_FOUND", "message": "Not Found", "implementationDetails": "filtered"}
```

- 404 у платформенных методов: «Not Found»; у региональных — «Data not found - …». «Не в игре»
  в spectator — это 404, а не пустой объект.
- Про 403 в документации: «There is no distinction made between an invalid path or invalid
  authorization credentials» — по телу не понять, ключ виноват или метод недоступен на этом типе ключа.
- Ответы не содержат пустых значений: поля с `null`/`[]`/пустой строкой просто отсутствуют.
  Все поля схем — опциональные.

## 5. Справочник эндпоинтов

Источник — reference портала: `https://developer.riotgames.com/api-details/<группа>`
(HTML-фрагмент с операциями и таблицами полей). Проверено 30.11.2026.

### 5.1 Account (региональный, группа `account-v1`)

| Метод | Путь | Результат |
|---|---|---|
| GET | `/riot/account/v1/accounts/by-riot-id/{gameName}/{tagLine}` | `AccountDto` |
| GET | `/riot/account/v1/accounts/by-puuid/{puuid}` | `AccountDto` |
| GET | `/riot/account/v1/accounts/me` | `AccountDto`, по Bearer-токену RSO |
| GET | `/riot/account/v1/active-shards/by-game/{val\|lor\|2xko}/by-puuid/{puuid}` | `ActiveShardDto`: `{puuid, game, activeShard}` |
| GET | `/riot/account/v1/region/by-game/{lol\|tft}/by-puuid/{puuid}` | `{puuid, game, region}` |

`AccountDto`: `puuid` (ровно 78 символов), `gameName`, `tagLine` — имя и тег «may be excluded
from the response if the account doesn't have» их.

Пример (наблюдение):

```http
GET https://europe.api.riotgames.com/riot/account/v1/accounts/by-riot-id/Sailor%20Saturn/RU1
```

```json
{"puuid": "Of29XrakcaOAmoRWOVKNvIpYa8KskM5gKturtwoNYpxYcNNk93IT39t4KbYZurZH-gxtrYZKfty68Q",
 "gameName": "Sailor Saturn", "tagLine": "RU1"}
```

`region/by-game/lol` для обоих тестовых аккаунтов вернул `"region": "ru"`,
`active-shards/by-game/val` — `"activeShard": "eu"`.

### 5.2 LoL

**Платформенный хост:**

| Группа | Путь | Результат |
|---|---|---|
| `summoner-v4` | `/lol/summoner/v4/summoners/by-puuid/{encryptedPUUID}` | `SummonerDTO`: `puuid`, `profileIconId`, `revisionDate`, `summonerLevel` |
| `summoner-v4` | `/lol/summoner/v4/summoners/me` | то же, по RSO |
| `league-v4` | `/lol/league/v4/entries/by-puuid/{encryptedPUUID}` | список `LeagueEntryDTO`; без ранга — `[]` |
| `league-v4` | `/lol/league/v4/{challenger\|grandmaster\|master}leagues/by-queue/{queue}` | `LeagueListDTO` |
| `league-v4` | `/lol/league/v4/entries/{queue}/{tier}/{division}` | список `LeagueEntryDTO` |
| `spectator-v5` | `/lol/spectator/v5/active-games/by-summoner/{encryptedPUUID}` | `CurrentGameInfo`; вне игры — 404 |
| `champion-mastery-v4` | `/lol/champion-mastery/v4/champion-masteries/by-puuid/{p}` | все `ChampionMasteryDto`, по убыванию очков |
| `champion-mastery-v4` | `/lol/champion-mastery/v4/champion-masteries/by-puuid/{p}/top?count=N` | топ-N, `count` по умолчанию 3 |
| `champion-mastery-v4` | `/lol/champion-mastery/v4/scores/by-puuid/{p}` | число — суммарный уровень мастерства |
| `champion-v3` | `/lol/platform/v3/champion-rotations` | `{sr, newplayer}` — ID бесплатных чемпионов для всех и для уровней до 11 |
| `lol-status-v4` | `/lol/status/v4/platform-data` | `PlatformDataDto` |

**Региональный хост:**

| Группа | Путь | Параметры |
|---|---|---|
| `match-v5` | `/lol/match/v5/matches/by-puuid/{puuid}/ids` | `startTime`, `endTime` (секунды), `queue` (int), `type` (`ranked`\|`normal`\|`tourney`\|`tutorial`), `start` (0), `count` (20, диапазон 0–100) |
| `match-v5` | `/lol/match/v5/matches/{matchId}` | `MatchDto` |
| `match-v5` | `/lol/match/v5/matches/{matchId}/timeline` | `TimelineDto` |
| `match-v5` | `/lol/match/v5/matches/replays` | по RSO-токену |

`LeagueEntryDTO`: `leagueId`, `puuid`, `queueType`, `tier`, `rank` (дивизион), `leaguePoints`,
`wins`, `losses`, `hotStreak`, `veteran`, `freshBlood`, `inactive`, `miniSeries` (`wins`,
`losses`, `progress`, `target` — только в промо-серии). Пример (наблюдение, сокращено):

```json
{"queueType": "RANKED_SOLO_5x5", "tier": "GOLD", "rank": "IV", "leaguePoints": 0,
 "wins": 34, "losses": 49}
```

(флаги `hotStreak`, `veteran`, `freshBlood`, `inactive` в ответе тоже есть — здесь опущены).

`CurrentGameInfo`: `gameId`, `gameType`, `gameStartTime` (мс; во время экрана загрузки — в
будущем), `mapId`, `gameLength` (секунды с начала игры), `platformId`, `gameMode`,
`gameQueueConfigId`, `bannedChampions`, `observers.encryptionKey`, `participants`.
`CurrentGameParticipant`: `puuid` («null when the player is anonym[ized]»), `teamId`,
`championId`, `spell1Id`, `spell2Id`, `profileIconId`, `bot`, `perks` (`perkIds`, `perkStyle`,
`perkSubStyle`), `gameCustomizationObjects`. В живых ответах есть ещё `riotId` — в reference
его нет, полагаться на него нельзя.

`MatchDto` → `metadata` (`matchId`, `dataVersion`, `participants` — PUUID'ы) и `info`:
`gameId`, `gameCreation`, `gameStartTimestamp`, `gameEndTimestamp` (мс), `gameDuration` (секунды),
`gameMode`, `gameType`, `gameVersion`, `mapId`, `platformId`, `queueId`, `teams`, `participants`.
`ParticipantDto` (140 полей): `puuid`, `riotIdGameName`, `riotIdTagline`, `championId`,
`championName`, `teamId`, `teamPosition`, `individualPosition`, `kills`, `deaths`, `assists`,
`win`, `champLevel`, `totalMinionsKilled`, `goldEarned`, `visionScore`, `summoner1Id`,
`summoner2Id`, `items` и т. д. `summonerName` пустой. `teams[].objectives`: `baron`, `champion`,
`dragon`, `horde`, `inhibitor`, `riftHerald`, `tower` (у каждого `first` и `kills`).

Идентификатор матча — `<РЕГИОН>_<id>`, например `EUW1_1234567890`. Список `/ids` отдаётся
от новых к старым. «The matchlist started storing timestamps on June 16th, 2021» — фильтр по
времени не находит матчи старше.

### 5.3 TFT

| Хост | Группа | Путь | Результат |
|---|---|---|---|
| платформенный | `tft-summoner-v1` | `/tft/summoner/v1/summoners/by-puuid/{encryptedPUUID}` | `SummonerDTO` (как в LoL) |
| платформенный | `tft-summoner-v1` | `/tft/summoner/v1/summoners/me` | по RSO |
| платформенный | `tft-league-v1` | `/tft/league/v1/by-puuid/{puuid}` | список `LeagueEntryDTO` |
| платформенный | `tft-league-v1` | `/tft/league/v1/rated-ladders/{queue}/top` | `TopRatedLadderEntryDto` |
| платформенный | `spectator-tft-v5` | `/lol/spectator/tft/v5/active-games/by-puuid/{encryptedPUUID}` | текущая игра |
| платформенный | `tft-status-v1` | `/tft/status/v1/platform-data` | `PlatformDataDto` |
| региональный | `tft-match-v1` | `/tft/match/v1/matches/by-puuid/{puuid}/ids` | `start`, `count` (20), `startTime`, `endTime` (секунды) |
| региональный | `tft-match-v1` | `/tft/match/v1/matches/{matchId}` | `MatchDto` |

`LeagueEntryDTO` в TFT: `queueType` (`RANKED_TFT`, `RANKED_TFT_TURBO`, `RANKED_TFT_DOUBLE_UP`),
`tier`, `rank`, `leaguePoints`, `wins` — «First placement», `losses` — «Second through eighth
placement». Для `RANKED_TFT_TURBO` вместо них `ratedTier` (ORANGE, PURPLE, …) и `ratedRating`,
а `tier`/`rank`/`leaguePoints`/`miniSeries` отсутствуют.

`MatchDto` → `info`: `game_datetime` (мс), `game_length` (секунды), `queue_id` (`queueId`
объявлен deprecated), `tft_game_type`, `tft_set_core_name`, `tft_set_number`, `mapId`,
`game_version`, `participants`. Участник: `puuid`, `riotIdGameName`, `riotIdTagline`,
`placement`, `win` (топ-4), `level`, `last_round`, `gold_left`, `players_eliminated`,
`total_damage_to_players`, `time_eliminated`, `companion`, `traits`, `units`.

### 5.4 VALORANT

Платформенные хосты: `na`, `br`, `latam`, `eu`, `ap`, `kr`.

| Группа | Путь | Результат |
|---|---|---|
| `val-content-v1` | `/val/content/v1/contents?locale=ru-RU` | `ContentDto`: `version`, `characters`, `maps`, `gameModes`, `acts`, … — каждый элемент `ContentItemDto` с локализованными именами |
| `val-match-v1` | `/val/match/v1/matchlists/by-puuid/{puuid}` | `{puuid, history: [{matchId, queueId, gameStartTimeMillis}]}` |
| `val-match-v1` | `/val/match/v1/matches/{matchId}` | `MatchDto`: `matchInfo` (`queueId`, `gameMode`, `isRanked`, `gameLengthMillis`, `mapId`, …) и `players` (`puuid`, `gameName`, `tagLine`, `teamId`, `partyId`, `characterId`, `stats`, `competitiveTier`) |
| `val-match-v1` | `/val/match/v1/recent-matches/by-queue/{queue}` | `{currentTime, matchIds}` |
| `val-ranked-v1` | `/val/ranked/v1/leaderboards/by-act/{actId}` | `LeaderboardDto` (`players` с `puuid`, `leaderboardRank`, `rankedRating`) |
| `val-status-v1` | `/val/status/v1/platform-data` | `PlatformDataDto` |
| `val-accolades-v1` | `/val/accolades/v1/players/{puuid}` | награды игрока |

- Эндпоинта «ранг конкретного игрока» нет: только лидерборд акта или `competitiveTier` внутри матча.
- `queueId` — строка, идентификаторы очередей берутся из `contents`.
- На development-ключе matchlist возвращает 403 (наблюдение); production-ключ у VALORANT
  требует RSO (раздел 3.5).

### 5.5 Устаревшее и как обновлять справочник

- В reference перечислены как удалённые: `featured-games`, `activations`, `champion-info`.
- Как обновить этот раздел: открыть `https://developer.riotgames.com/api-details/<группа>`
  и сверить список операций; имена групп — в навигации `https://developer.riotgames.com/apis`.
- Дата последней сверки — в шапке документа.

## 6. Статические данные

| Что | URL | Примечание |
|---|---|---|
| Версии | `https://ddragon.leagueoflegends.com/api/versions.json` | новый патч первым элементом; 30.11.2026 — `16.23.1` |
| Чемпионы | `https://ddragon.leagueoflegends.com/cdn/{version}/data/ru_RU/champion.json` | словарь по английскому имени; `key` — строка с числовым ID, `name` — русское название |
| Иконка чемпиона | `https://ddragon.leagueoflegends.com/cdn/{version}/img/champion/{Id}.png` | `Id` — поле `id` из `champion.json` |
| Очереди TFT | `https://ddragon.leagueoflegends.com/cdn/{version}/data/ru_RU/tft-queues.json` | `data["<id>"]` → `{id, name, queueType, image}`; 30.11.2026 — 12 очередей (1090 ОБЫЧНАЯ, 1100 РАНГОВАЯ, 1130 ВА-БАНК, 1160 ДВОЙНОЙ УДАР, …) |
| Константы LoL | `https://static.developer.riotgames.com/docs/lol/{файл}.json` | `queues`, `gameModes`, `gameTypes`, `maps`, `seasons` — доступны; `champions`, `items`, `summoner-spells`, `runesReforged`, `tiers` — 403 |
| Dragontail | `https://ddragon.leagueoflegends.com/cdn/dragontail-{version}.tgz` | архив всех ассетов патча |

- `queues.json`: 99 очередей `{queueId, map, description, notes}`. Актуальные: 400 Draft Pick,
  420 Ranked Solo, 430 Blind Pick, 440 Ranked Flex, 450 ARAM, 480 Swiftplay, 490 Quickplay,
  700/720 Clash, 1700/1710 Arena, 1810–1840 Swarm, 1900 Pick URF, 2300 Brawl, 2400 ARAM: Mayhem.
- `gameModes.json`: 22 кода (CLASSIC, ARAM, URF, SWIFTPLAY, BRAWL, …). В нём **нет** кодов
  KIWI (ARAM: Mayhem), CHERRY (Arena) и Swarm — поэтому название режима ищем сначала по
  `queueId`, потом по `gameMode`, и только потом показываем сырой код (`services/riot_static.py`).
- `maps.json`: 11 Summoner's Rift, 12 Howling Abyss, 21 Nexus Blitz, 22 Convergence (TFT),
  30 Rings of Wrath (Arena), 35 The Bandlewood (Brawl).
- В Data Dragon нет файла очередей LoL — только `queues.json` со static-хоста.

## 7. RSO — Riot Sign On

- «RSO (Riot Sign On), allows players to safely link their Riot Account to other applications.
  This access is only available to developers with Production Level API Keys.»
- После одобрения production-заявки: «If approved, we will contact you in the developer portal
  app messaging to kick off the RSO integration process».

| Действие | Адрес |
|---|---|
| Авторизация | `GET https://auth.riotgames.com/authorize?client_id=…&redirect_uri=…&response_type=code&scope=openid+offline_access` (+ `state`, PKCE S256) |
| Токен | `POST https://auth.riotgames.com/token` — `grant_type=authorization_code`, `code`, `redirect_uri`; аутентификация клиента «Client Secret Basic» или «Private Key JWT» |
| Обновление | там же, `grant_type=refresh_token` |
| Данные пользователя | `GET https://auth.riotgames.com/userinfo` (Bearer) |
| Ключи проверки JWT | `https://auth.riotgames.com/jwks.json` |
| Аккаунт | `GET https://{americas\|europe\|asia}.api.riotgames.com/riot/account/v1/accounts/me` (Bearer) |

- Минимальные scopes из документации — `openid offline_access`.
- «The accounts data return from each cluster is identical. We recommend using the cluster
  closest to your servers» — для аккаунта достаточно одного кластера.
- Сроки жизни RSO-токенов в найденных документах не описаны; сервис их не хранит — сразу
  обменивает код на аккаунт (`services/riot_oauth.py`).

## 8. Условия использования — кратко

Чтобы случайно не нарушить правила:

1. **Продукт зарегистрирован**, новые функции согласованы на странице продукта.
2. **Сайт** с ToS и Privacy Policy; **дисклеймер** Riot на видном месте.
3. **Ключ** — только в переменных окружения, никогда в коде, репозитории, URL и логах.
4. **Вид использования** — только из разрешённых списков (раздел 3.4). Наши: показ собственной
   статистики игрока, помощь стриму.
5. **Нельзя**: считать MMR/ELO, показывать соперников до матча (скаутинг), отдавать данные,
   которых нет в клиенте, деанонимизировать скрытых игроков, делать ставки и криптовалюту.
6. **Согласие игрока**: личные данные — только после привязки аккаунта; для VALORANT —
   обязательно через RSO; уведомление, что привязка делает данные публичными.
7. **Данные**: удалять по запросу игрока и при отвязке; не хранить лишнее.
8. **Деньги**: Riot-функции бесплатны; донаты и подписки разрешены, ставок нет.
9. **Ассеты**: Data Dragon и официальные наборы; логотипы Riot — только когда без них нельзя;
   название продукта не должно намекать на принадлежность Riot.
10. **Лимиты**: соблюдать лимиты ключа, обрабатывать 429, не обходить лимиты вторыми ключами.

## 9. Особенности и открытые вопросы

- **История матчей RU-аккаунта.** Наблюдение: `match-v5` для одного RU-аккаунта отдавал
  последним матч от 29.07.2026, хотя аккаунт играл 30.11.2026. Для `!катки` это значит, что
  ответ может оказаться пустым даже после игры. Причина не выяснена.
- **TFT spectator на development-ключе** вернул 403. Это либо ограничение ключа, либо неверный
  путь; путь сверен с reference. Проверить на personal-ключе.
- **VALORANT** на development-ключе: 403 на matchlist и spectator, 200 на `contents` и `status`.
- **op.gg**: ссылка вида `https://op.gg/ru/lol/summoners/ru/Eat%20Me%20OwO-MEOW` (платформа `ru`,
  наблюдение — 200). Слаги остальных платформ в таблице `OPGG_PLATFORM_SLUG` не проверялись живьём.
- **RSO** нельзя проверить до выдачи клиента; сценарий реализован по документации.
- **Форма заявки**: поля «New Product Application» и лимит описания — в разделе 2.1 (наблюдение);
  точные названия статусов заявки в документации не описаны.
- **Personal-заявка LoL** одобрена сразу после отправки, без видимого ревью (наблюдение
  30.11.2026). Что Riot при этом проверяет, из документации не следует.
