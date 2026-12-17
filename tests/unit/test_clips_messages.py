"""Юнит-тесты сборки поста о клипе / ярком моменте (services/clips_messages.py)."""

import html
import re

from services.clips_messages import (
    build_clip_post,
    build_highlight_post,
    category_url,
    channel_url,
    format_duration,
    parse_video_duration,
    post_for_row,
    thumbnail_url,
    vod_moment_url,
)

CLIP_URL = "https://clips.twitch.tv/AwkwardHelplessSalamanderSwiftRage"
META = {
    "creator_login": "blacknova03",
    "broadcaster_login": "chewiemelodies",
    "broadcaster_name": "ChewieMelodies",
    "game_name": "Just Chatting",
    "duration": 32.4,
    "video_id": "205586603",
    "vod_offset": 480,
    "stream_title": "Вечерний стрим",
}


def plain(text: str) -> str:
    """Текст без разметки — как его видит читатель поста."""
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def test_channel_url_uses_login_lowercase() -> None:
    assert channel_url("BlackNova03") == "https://www.twitch.tv/blacknova03"


def test_category_url_uses_legacy_name_route() -> None:
    """Slug каталога из названия не выводится («&» → and) — идём через адрес по имени."""
    url = category_url("Games + Demos")
    assert url == "https://www.twitch.tv/directory/game/Games%20%2B%20Demos"


def test_format_and_parse_duration() -> None:
    assert format_duration(32.9) == "0:32"
    assert format_duration(3723) == "1:02:03"
    assert format_duration(None) is None
    assert parse_video_duration("1h2m3s") == 3723
    assert parse_video_duration("12m34s") == 754
    assert parse_video_duration("45s") == 45
    assert parse_video_duration("soon") is None
    assert parse_video_duration(None) is None


def test_vod_moment_url() -> None:
    assert vod_moment_url("205586603", 480) == "https://www.twitch.tv/videos/205586603?t=0h08m00s"
    assert vod_moment_url("1", 3723) == "https://www.twitch.tv/videos/1?t=1h02m03s"


def test_thumbnail_url_substitutes_sizes() -> None:
    template = "https://clips-media-assets2.twitch.tv/abc-preview-%{width}x%{height}.jpg"
    assert thumbnail_url(template, 260, 147) == "https://clips-media-assets2.twitch.tv/abc-preview-260x147.jpg"
    assert thumbnail_url(None, 260, 147) is None
    assert thumbnail_url("", 260, 147) is None


def test_clip_post_full() -> None:
    post = build_clip_post(
        title="babymetal",
        url=CLIP_URL,
        creator_name="BlackNova03",
        broadcaster_login="chewiemelodies",
        broadcaster_name="ChewieMelodies",
        meta=META,
    )

    assert post.text == (
        f'🎬 <a href="{CLIP_URL}">babymetal</a>\n'
        '👤 Автор: <a href="https://www.twitch.tv/blacknova03">BlackNova03</a>\n'
        '📺 Канал: <a href="https://www.twitch.tv/chewiemelodies">ChewieMelodies</a>\n'
        '🎮 Категория: <a href="https://www.twitch.tv/directory/game/Just%20Chatting">Just Chatting</a>\n'
        "📌 Стрим: Вечерний стрим\n"
        "⏱ 0:32"
    )
    # Клип — первая ссылка: по ней Telegram строит превью поста.
    assert post.text.index(CLIP_URL) < post.text.index("blacknova03")
    assert post.buttons == [
        {"text": "клип", "url": CLIP_URL},
        {"text": "канал", "url": "https://www.twitch.tv/chewiemelodies"},
        {"text": "момент в VOD", "url": "https://www.twitch.tv/videos/205586603?t=0h08m00s"},
    ]


def test_clip_post_escapes_twitch_values() -> None:
    post = build_clip_post(
        title='Pog & <3 " champ"',
        url=CLIP_URL,
        creator_name="<b>Owner</b>",
        broadcaster_login="streamer",
        broadcaster_name="Stream&Co",
        meta={**META, "stream_title": "5 < 7 & 6 > 2", "game_name": "A&B"},
    )

    # В тексте экранируются & < >; кавычки вне атрибутов не требуют экранирования.
    assert "&amp;" in post.text
    assert "&lt;3" in post.text
    assert '" champ"' in post.text
    assert "<b>Owner</b>" not in post.text
    assert "Stream&amp;Co" in post.text
    assert "A&amp;B" in post.text
    # Читатель видит оригинальные названия, а не разметку.
    assert 'Pog & <3 " champ"' in plain(post.text)
    assert "<b>Owner</b>" in plain(post.text)


def test_clip_post_without_optional_data() -> None:
    post = build_clip_post(
        title="Клип",
        url=CLIP_URL,
        creator_name="Viewer",
        broadcaster_login="streamer",
        broadcaster_name=None,
        meta={},
    )

    # Нет логина автора — просто имя; нет категории/стрима/длительности — нет строк.
    assert post.text == (
        f'🎬 <a href="{CLIP_URL}">Клип</a>\n'
        "👤 Автор: Viewer\n"
        '📺 Канал: <a href="https://www.twitch.tv/streamer">streamer</a>'
    )
    # Без video_id/vod_offset кнопки «момент в VOD» нет.
    assert post.buttons == [
        {"text": "клип", "url": CLIP_URL},
        {"text": "канал", "url": "https://www.twitch.tv/streamer"},
    ]


def test_clip_post_vod_button_requires_integer_offset() -> None:
    post = build_clip_post(
        title="Клип",
        url=CLIP_URL,
        creator_name=None,
        broadcaster_login="streamer",
        broadcaster_name=None,
        meta={"video_id": "123", "vod_offset": None},
    )
    assert "👤" not in post.text
    assert [button["text"] for button in post.buttons] == ["клип", "канал"]


def test_clip_post_fits_caption_limit() -> None:
    post = build_clip_post(
        title="Клип",
        url=CLIP_URL,
        creator_name="Viewer",
        broadcaster_login="streamer",
        broadcaster_name=None,
        meta={"game_name": "G" * 100, "stream_title": "S" * 1200, "duration": 10},
    )
    assert len(plain(post.text)) <= 1024
    assert "📌 Стрим" not in post.text


def test_highlight_post() -> None:
    post = build_highlight_post(
        title="Лучшие моменты",
        url="https://www.twitch.tv/videos/111",
        meta={"broadcaster_login": "streamer", "broadcaster_name": "Streamer", "duration": "12m34s"},
    )

    assert post.text == (
        '⭐ <a href="https://www.twitch.tv/videos/111">Лучшие моменты</a>\n'
        '📺 Канал: <a href="https://www.twitch.tv/streamer">Streamer</a>\n'
        "⏱ 12:34"
    )
    assert post.buttons == [
        {"text": "момент", "url": "https://www.twitch.tv/videos/111"},
        {"text": "канал", "url": "https://www.twitch.tv/streamer"},
    ]


def test_post_for_row_dispatches_by_kind() -> None:
    from types import SimpleNamespace

    clip = SimpleNamespace(
        kind="clip",
        title="Клип",
        url=CLIP_URL,
        creator_name="Viewer",
        meta={"broadcaster_login": "streamer", "broadcaster_name": None},
    )
    highlight = SimpleNamespace(
        kind="highlight",
        title="Момент",
        url="https://www.twitch.tv/videos/9",
        creator_name=None,
        meta=None,
    )

    assert post_for_row(clip).text.startswith("🎬 ")
    assert post_for_row(highlight).text == '⭐ <a href="https://www.twitch.tv/videos/9">Момент</a>'
