# ruff: noqa: S101, S105, S106, S107

"""Регрессия P0 (ревью №2): публичный API рейтингов трусов должен быть завайрен
в DI-контейнер — без wiring `Depends(Provide[Container.pants])` остаётся маркером
и все эндпоинты /api/pants/* отдают 500 в проде. HTTP-тест не помогает: wire()
вызывается только в lifespan, который в ASGI-тестах не стартует — проверяем
список модулей напрямую.
"""

from container import Container


def test_pants_api_module_wired():
    assert "routers.api.pants" in Container.wiring_config.modules


def test_pages_module_wired():
    # Страницы /pants (routers/web/pages.py) тоже используют Provide-инъекции
    assert "routers.web.pages" in Container.wiring_config.modules
