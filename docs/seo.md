# SEO: sitemap.xml, robots.txt, Schema.org, FAQ

> При изменении правил индексации, состава sitemap или JSON-LD — обнови этот файл
> в том же коммите.

## robots.txt (`static/robots.txt`)

- Отдаётся роутом `/robots.txt` (`routers/robots/for_robots.py`), источник — статический файл.
- Семантика правил — как у поисковых краулеров (`is_disallowed`): правило без `$` —
  **префикс** (`/panel` закрывает и `/panel/tts`, и `/panel/chatbot`; `/login` — и
  `/login-callback`), `*` — любые символы, `$` в конце — только точный адрес.
- Закрытые редиректы: `/panel` (анониму — редирект на главную) и `/pants/collection$`
  (без логина — редирект; страницы `/pants/collection/<логин>` остаются открыты).
- Админ-страницы: `/admin` — префикс, закрывает и `/admin`, и `/admin/boosters` (сессия +
  Basic-auth, только владелец; docs/boosty.md).
- Файл — единственный источник правил: вычитание адресов из sitemap читает его же, поэтому
  правило и sitemap не расходятся.

## sitemap.xml (`/sitemap.xml`)

Генерируется на каждый запрос (`generate_sitemap`) из двух частей:

1. **Статические адреса** (`static_sitemap_paths`) — пути схемы OpenAPI минус:
   - сам sitemap и документация (`SITEMAP_IGNORED_PATHS`);
   - пути с параметрами — вычищенный `{параметр}` оставляет хвостовой `/`, такой страницы
     нет (`/pants/{channel_login}`, `/profile/{login}`);
   - заблокированные в robots.txt.

   Priority `1` — `SITEMAP_PRIORITY_1_PATHS` (главная, FAQ, о сервисе, стримеры, roadmap),
   остальным `0.5`. Публичная страница попадает в sitemap автоматически, если у неё есть
   GET-роут в OpenAPI (без `include_in_schema=False`) и она не закрыта в robots.txt.
2. **Страницы трусов** — `services.pants.fetch_sitemap_pages` (docs/pants.md): `/pants/collection/<чаттер>`
   (непустые коллекции) и `/pants/<канал>` (каналы с пользователем сайта), свежие первыми,
   с `<lastmod>` — датой последней передачи. Лимит каждого вида — `SITEMAP_MAX_PANTS_PATHS`
  (у протокола — 50 000 `<url>` на файл). robots.txt применяется и к ним.

**Известное ограничение:** статическая часть — «всё, что не закрыто в robots.txt», поэтому
страницы, доступные только после входа (`/stats`, `/bans`, `/stickers`, `/debug`, …),
OAuth-колбэки (`/auth/*`, `/memealerts/*`), `/logout` и `/cmdlist` без параметра в sitemap
попадают. Для краулера это редиректы и ошибки; закрываются строкой в robots.txt.

## Schema.org (JSON-LD)

- Каждый блок `application/ld+json` на страницях каталога — валидный JSON:
  `tests/front/test_templates.py::test_json_ld_blocks_are_valid`.
- `utils/jsonld.py` (глобал шаблонов `jsonld`): `page_graph` — страница (`WebPage`/
  `CollectionPage`) + `BreadcrumbList`, связанные `@id`; `twitch_person` — `Person` со
  `sameAs` на Twitch-канал. Шаблон собирает граф из собственных блоков (`self.title()`,
  `self.description()`, `self.canonical_url()`) и печатает `{{ graph | tojson(indent=2) }}` —
  разметка не расходится с `<title>`/description/canonical.
- Страницы трусов: `/pants` — `WebPage`; `/pants/<канал>` — `WebPage` + `about: Person`
  канала; `/pants/collection/<чаттер>` — `CollectionPage` + `about: Person`. Заглушка 404 —
  `noindex`, без графа.

## FAQ (`/faq`)

- Контент — `FAQ_SECTIONS` в `routers/web/pages.py` (`FaqSection` → `FaqItem`). Ответ —
  HTML (`Markup`, доверенные строки модуля): `<p>`, списки, команды в `<code>`, ссылки.
- Один источник для страницы и разметки: `templates/faq.html` рендерит видимые ответы и
  `FAQPage` из одного списка; `acceptedAnswer.text` — `FaqItem.answer_text` (ответ без тегов).
- Якоры: раздел — `#faq-<id>`, пункт — `#faq-<id>-<n>`; `id` раздела — `[a-z0-9-]+`, на него
  можно ссылаться из ответов (`<a href="#faq-commands">`).
- Команды `!…` в тексте сверяются с реестром алиасов
  (`tests/unit/test_faq.py::test_every_command_mentioned_is_registered`): убрали или
  переименовали команду — обновите FAQ.
- Фич закрытой беты (Riot) в публичном FAQ быть не должно — проверяет тест.
- В шаблоне нет `<section>`: глобальный CSS стилизует все `section` (hover-тень,
  центровка `h3`).
- Каталог фронт-тестов (`tests/front/pages.py`) рендерит `/faq` с реальным `FAQ_SECTIONS`.

## Тесты

`tests/unit/test_for_robots.py` (robots.txt, правила, sitemap end-to-end — запись в журнал
→ адрес в sitemap), `tests/unit/test_pants_service.py::TestSitemapPages` (адреса трусов на
реальной БД), `tests/unit/test_faq.py`, `tests/unit/test_jsonld.py`,
`tests/front/test_templates.py`.
