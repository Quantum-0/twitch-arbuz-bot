"""Сборка поста о клипе / ярком моменте для Telegram: HTML-текст и кнопки.

Чистые функции без I/O: поллер собирает пост из строки журнала (``ClipDelivery``)
и её ``meta`` — те же данные используются при повторных отправках. Всё, что
приходит из Twitch, экранируется: текст уходит с ``parse_mode="HTML"``.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

# Лимит Telegram на подпись к медиа — уже после снятия разметки.
_CAPTION_LIMIT = 1024

_TAG_RE = re.compile(r"<[^>]+>")
# Формат duration у Get Videos: «1h2m3s», «12m34s», «45s».
_VIDEO_DURATION_RE = re.compile(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?")


@dataclass(frozen=True)
class ClipPost:
    """Готовый пост: текст с HTML-разметкой и кнопки под ним."""

    text: str
    buttons: list[dict[str, str]]


def escape_text(value: str) -> str:
    """Экранировать текст для HTML-разметки Telegram (не для атрибутов)."""
    return html.escape(value, quote=False)


def _link(url: str, text: str) -> str:
    return f'<a href="{html.escape(url, quote=True)}">{escape_text(text)}</a>'


def channel_url(login: str) -> str:
    """Ссылка на канал по логину Twitch (не по отображаемому имени)."""
    return f"https://www.twitch.tv/{login.strip().lower()}"


def category_url(name: str) -> str:
    """Ссылка на страницу категории в каталоге Twitch.

    Helix не отдаёт URL категории, а slug каталога из названия не выводится
    (``Talk Shows & Podcasts`` → ``talk-shows-and-podcasts``, акценты
    отбрасываются). Поэтому используем адрес по имени —
    ``/directory/game/<имя>``: Twitch сам резолвит имя и перенаправляет на
    каноническую страницу (проверено в браузере, 17.12.2026). Название
    берётся из Get Games — актуальное; несуществующее имя даёт «Category does
    not exist».
    """
    return f"https://www.twitch.tv/directory/game/{quote(name, safe='')}"


def vod_moment_url(video_id: str, offset_seconds: int) -> str:
    """Ссылка на место в записи стрима (формат t= у Twitch — «0h8m0s»)."""
    h, rest = divmod(max(int(offset_seconds), 0), 3600)
    m, s = divmod(rest, 60)
    return f"https://www.twitch.tv/videos/{video_id}?t={h}h{m:02d}m{s:02d}s"


def thumbnail_url(template: str | None, width: int, height: int) -> str | None:
    """Подставить размеры в шаблон превью Twitch (``...-preview-%{width}x%{height}.jpg``)."""
    if not template:
        return None
    return template.replace("%{width}", str(width)).replace("%{height}", str(height))


def parse_video_duration(value: str | None) -> int | None:
    """«1h2m3s» → 3723; None, если формат не распознан."""
    if not value:
        return None
    matched = _VIDEO_DURATION_RE.fullmatch(value.strip())
    if matched is None or not any(matched.groups()):
        return None
    h, m, s = (int(group) if group else 0 for group in matched.groups())
    return h * 3600 + m * 60 + s


def format_duration(seconds: float | int | None) -> str | None:
    """Секунды → «0:32» / «1:02:03»."""
    if seconds is None:
        return None
    h, rest = divmod(int(seconds), 3600)
    m, s = divmod(rest, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _plain_len(text: str) -> int:
    return len(html.unescape(_TAG_RE.sub("", text)))


def _join(lines: list[str]) -> str:
    """Собрать текст; при выходе за лимит подписи жертвуем необязательными строками."""
    text = "\n".join(lines)
    if _plain_len(text) <= _CAPTION_LIMIT:
        return text
    for prefix in ("📌 ", "⏱ "):
        lines = [line for line in lines if not line.startswith(prefix)]
        text = "\n".join(lines)
        if _plain_len(text) <= _CAPTION_LIMIT:
            break
    return text


def _channel_line(login: str | None, name: str | None) -> str:
    label = name or login or ""
    linked = _link(channel_url(login), label) if login and label else escape_text(label)
    return f"📺 Канал: {linked}"


def build_clip_post(
    *,
    title: str,
    url: str,
    creator_name: str | None,
    broadcaster_login: str | None,
    broadcaster_name: str | None,
    meta: dict[str, Any] | None,
) -> ClipPost:
    """Пост о клипе: название (ссылка на клип — первая ссылка, по ней строится превью),
    автор, канал, категория, название стрима, длительность и кнопки."""
    meta = meta or {}
    lines = [f"🎬 {_link(url, title or url)}"]

    if creator_name:
        creator_login = meta.get("creator_login")
        author = _link(channel_url(creator_login), creator_name) if creator_login else escape_text(creator_name)
        lines.append(f"👤 Автор: {author}")

    lines.append(_channel_line(broadcaster_login, broadcaster_name))

    game_name = meta.get("game_name")
    if game_name:
        lines.append(f"🎮 Категория: {_link(category_url(game_name), game_name)}")

    stream_title = meta.get("stream_title")
    if stream_title:
        lines.append(f"📌 Стрим: {escape_text(stream_title)}")

    duration = format_duration(meta.get("duration"))
    if duration:
        lines.append(f"⏱ {duration}")

    buttons = [{"text": "клип", "url": url}]
    if broadcaster_login:
        buttons.append({"text": "канал", "url": channel_url(broadcaster_login)})
    video_id, vod_offset = meta.get("video_id"), meta.get("vod_offset")
    # Смещение в записи Twitch отдаёт с задержкой в несколько минут — кнопка не всегда есть.
    if video_id and isinstance(vod_offset, int):
        buttons.append({"text": "момент в VOD", "url": vod_moment_url(video_id, vod_offset)})

    return ClipPost(text=_join(lines), buttons=buttons)


def build_highlight_post(*, title: str, url: str, meta: dict[str, Any] | None) -> ClipPost:
    """Пост о ярком моменте: Helix не отдаёт ни автора-редактора, ни категорию —
    только название, канал и длительность."""
    meta = meta or {}
    lines = [f"⭐ {_link(url, title or url)}"]
    if meta.get("broadcaster_login") or meta.get("broadcaster_name"):
        lines.append(_channel_line(meta.get("broadcaster_login"), meta.get("broadcaster_name")))
    duration = format_duration(parse_video_duration(meta.get("duration")))
    if duration:
        lines.append(f"⏱ {duration}")

    buttons = [{"text": "момент", "url": url}]
    if meta.get("broadcaster_login"):
        buttons.append({"text": "канал", "url": channel_url(meta["broadcaster_login"])})
    return ClipPost(text=_join(lines), buttons=buttons)


def post_for_row(row: Any) -> ClipPost:
    """Собрать пост из строки журнала (``ClipDelivery`` или совместимый объект)."""
    meta = dict(row.meta or {})
    if row.kind == "highlight":
        return build_highlight_post(title=row.title, url=row.url, meta=meta)
    return build_clip_post(
        title=row.title,
        url=row.url,
        creator_name=row.creator_name,
        broadcaster_login=meta.get("broadcaster_login"),
        broadcaster_name=meta.get("broadcaster_name"),
        meta=meta,
    )
