# ruff: noqa: S101, SLF001

"""Юнит-тесты OpenAIClient (services/ai.py): как референсы уходят в images.edit.

Сеть не трогаем: ``_client`` подменяется фейком с AsyncMock на ``images.edit``.
"""

import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock

from services.ai import OpenAIClient


def make_client(edit_result):
    client = OpenAIClient(db_session_factory=lambda: None)
    client._client = SimpleNamespace(images=SimpleNamespace(edit=AsyncMock(return_value=edit_result)))
    return client


def make_edit_result(png=b"png-bytes", cost=1.25):
    return SimpleNamespace(
        data=[SimpleNamespace(b64_json=base64.b64encode(png).decode())],
        usage=SimpleNamespace(cost_rub=cost),
    )


async def test_generate_sticker_by_refs_names_files_by_position_in_order():
    client = make_client(make_edit_result())

    image, cost = await client.generate_sticker_by_refs(
        "prompt", refs=[b"first", b"second", b"third"], model="gpt-image-2.5-flare", background="transparent"
    )

    assert (image, cost) == (b"png-bytes", 1.25)
    edit = client._client.images.edit
    edit.assert_awaited_once()
    kwargs = edit.await_args.kwargs
    # Каждая картинка — отдельная часть image[]; имя позиционное, порядок = порядок списка.
    # Имена файлов модель не видит — привязка к персонажам идёт текстом промпта (TWI-48).
    assert kwargs["image"] == [
        ("image_0.png", b"first", "image/png"),
        ("image_1.png", b"second", "image/png"),
        ("image_2.png", b"third", "image/png"),
    ]
    assert kwargs["prompt"] == "prompt"
    assert kwargs["model"] == "gpt-image-2.5-flare"
    assert kwargs["background"] == "transparent"
