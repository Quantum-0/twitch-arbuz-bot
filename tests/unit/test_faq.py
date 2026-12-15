# ruff: noqa: S101, S105, S106, S107, ARG001, ARG002, ARG005, PT011, SLF001

"""FAQ (/faq): страница и её Schema.org-разметка строятся из одного списка (docs/seo.md)."""

import json
import re
from collections.abc import AsyncIterator

import pytest
from httpx import ASGITransport, AsyncClient

from database.models import TwitchUserSettings
from main import app
from routers.web.pages import FAQ_SECTIONS, FaqItem, _html_to_text
from twitch.chat.base.base_command import Command

LD_JSON_RE = re.compile(r'<script type="application/ld\+json">(.*?)</script>', re.DOTALL)
ANSWER_RE = re.compile(r'<div class="faq-answer">(.*?)</div>', re.DOTALL)
COMMAND_RE = re.compile(r"!(\w+)")

# Запросы, ради которых раздел и писался: вопрос с каждым — на месте
SEO_QUESTIONS = (
    "как подключить команды",
    "как настроить чат-бота",
    "что за розыгрыш трусов на твиче",
    "команда трусы на твиче",
    "почему на твиче разыгрывают трусы",
    "как узнать, какие трусы на мне",
    "как посмотреть коллекцию своих трусов",
    "как посмотреть коллекцию трусов конкретного пользователя",
    "как поменять трусы на твиче",
    "как узнать, сколько трусов я собрал",
    "где посмотреть общий рейтинг трусов по твичу",
)


def _items() -> list[FaqItem]:
    return [item for section in FAQ_SECTIONS for item in section.items]


def _all_text() -> str:
    parts = [section.title for section in FAQ_SECTIONS]
    parts += [item.question for item in _items()]
    parts += [item.answer_text for item in _items()]
    return " ".join(parts)


@pytest.fixture
async def client(session_override) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


def _faq_page(html: str) -> dict:
    return next(json.loads(block) for block in LD_JSON_RE.findall(html) if json.loads(block).get("@type") == "FAQPage")


class TestFaqPage:
    async def test_markup_mirrors_visible_page(self, client):
        html = (await client.get("/faq")).text
        main_entity = _faq_page(html)["mainEntity"]

        assert [question["name"] for question in main_entity] == [item.question for item in _items()]
        # Вопросы и ответы в разметке ровно те, что видит пользователь
        answers = ANSWER_RE.findall(html)
        assert len(answers) == len(main_entity)
        for entity, answer_html in zip(main_entity, answers, strict=True):
            text = entity["acceptedAnswer"]["text"]
            assert entity["@type"] == "Question"
            assert entity["acceptedAnswer"]["@type"] == "Answer"
            assert "<" not in text
            assert text == _html_to_text(answer_html)

    async def test_answers_are_rendered_as_html(self, client):
        """Ответ — доверенный HTML: экранирование превратило бы его в видимые теги на странице."""
        html = (await client.get("/faq")).text
        assert "&lt;p&gt;" not in html
        assert '<a href="https://www.twitch.tv/quantum075">Quantum075</a>' in html
        assert '<a href="https://www.python.org/">Python</a>' in html
        assert 'href="/pants/collection/quantum075"' in html

    async def test_every_json_ld_block_is_valid(self, client):
        html = (await client.get("/faq")).text
        blocks = LD_JSON_RE.findall(html)

        assert [json.loads(block)["@type"] for block in blocks] == ["WebSite", "BreadcrumbList", "FAQPage"]

    async def test_anchor_links_resolve(self, client):
        """Ссылки содержания и переходы между ответами ведут на существующие якоря."""
        html = (await client.get("/faq")).text
        anchors = set(re.findall(r'id="(faq-[^"]+)"', html))

        assert anchors
        for href in re.findall(r'href="(#[^"]+)"', html):
            assert href[1:] in anchors


class TestFaqContent:
    def test_answers_seo_questions(self):
        text = _all_text().casefold()
        for phrase in SEO_QUESTIONS:
            assert phrase in text, phrase

    def test_questions_are_unique(self):
        questions = [item.question for item in _items()]
        assert len(questions) == len(set(questions))

    def test_section_ids_are_unique(self):
        ids = [section.id for section in FAQ_SECTIONS]
        assert len(ids) == len(set(ids))
        assert all(re.fullmatch(r"[a-z0-9-]+", section_id) for section_id in ids)

    def test_every_command_mentioned_is_registered(self):
        """Опечатка в алиасе или убранная команда — тест роняет: в FAQ нет несуществующих команд."""
        mentioned = set(COMMAND_RE.findall(_all_text()))

        assert mentioned <= _registered_command_aliases(), mentioned - _registered_command_aliases()

    def test_closed_beta_features_are_not_mentioned(self):
        """Riot — закрытая бета (docs/riot.md, «Изоляция вне беты»): публичный FAQ её не рекламирует."""
        text = _all_text().casefold()

        for word in ("riot", "ранг", "league of legends", "valorant", "tft"):
            assert word not in text, word

    def test_shared_chat_answer_follows_setting_default(self):
        """Ответ про общие чаты утверждает умолчание ``allow_shared_chat`` — оно не должно
        разойтись с моделью (в тексте легко написать «выключено» вместо «включено»)."""
        allowed_by_default = TwitchUserSettings.__table__.c.allow_shared_chat.default.arg
        (answer,) = [item.answer_text for item in _items() if item.question == "Работает ли бот в общих чатах?"]

        assert ("по умолчанию бот отвечает" in answer) is bool(allowed_by_default)


def _registered_command_aliases() -> set[str]:
    import twitch.chat.commands  # noqa: F401  — импортирует все команды пакета

    aliases: set[str] = set()
    stack = [Command]
    while stack:
        for subclass in stack.pop().__subclasses__():
            stack.append(subclass)
            command_aliases = getattr(subclass, "command_aliases", None)
            if isinstance(command_aliases, list | tuple):
                aliases.update(command_aliases)
    return aliases


class TestHtmlToText:
    def test_block_tags_become_line_breaks(self):
        html = "<p>Первый <b>абзац</b>.</p><ul><li>один &amp; два</li><li>три</li></ul>"

        assert _html_to_text(html) == "Первый абзац.\nодин & два\nтри"

    def test_inline_tags_are_stripped(self):
        assert _html_to_text("<p>Напишите <code>!трусы</code> — и <i>готово</i></p>") == "Напишите !трусы — и готово"
