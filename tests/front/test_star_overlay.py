"""Страница оверлея «Звёздочка» (overlays/star.html + static/js/star.js): фигура из параметра ``image``
(звёздочка, шарик, сердечко, своя картинка канала), анимированная картинка кадрами, фолбэк в звёздочку
и фикс разрыва ниточки по Heat (после 100 взаимодействий, а не до).

Соединение Heat — фиктивное (helpers.FAKE_EVENT_SOURCE): события ``heat:message`` шлём вручную."""

from playwright.async_api import Page

from tests.front import api_mocks
from tests.front.helpers import FAKE_EVENT_SOURCE, expect_console_error

STAR_PAGE = "/overlay/star"
DELETED_IMAGE = "cccccccc-0000-4000-8000-000000000000"


async def open_overlay(page: Page, server_url: str, **params: str) -> None:
    await page.add_init_script(FAKE_EVENT_SOURCE)
    query = "&".join(f"{key}={value}" for key, value in {"channel_id": "42", **params}.items())
    await page.goto(f"{server_url.rstrip('/')}{STAR_PAGE}?{query}")
    await page.wait_for_function("typeof starPoint !== 'undefined' && typeof drawFigure === 'function'")


async def pixel(page: Page, dx: float = 0.0, dy: float = 0.0) -> list[int]:
    """RGBA пикселя канваса со смещением от центра фигуры (dx/dy — в долях SIZE)."""
    return await page.evaluate(
        """([dx, dy]) => {
            const data = document.getElementById("canvas").getContext("2d")
                .getImageData(Math.round(starPoint.x + dx * SIZE), Math.round(starPoint.y + dy * SIZE), 1, 1).data;
            return [...data];
        }""",
        [dx, dy],
    )


async def snapshot(page: Page) -> str:
    return await page.evaluate("document.getElementById('canvas').toDataURL()")


async def heat_click(page: Page, x: float = 0.9, y: float = 0.1) -> None:
    await page.evaluate("([x, y]) => window.dispatchEvent(new CustomEvent('heat:message', {detail: {x, y}}))", [x, y])


async def heat_state(page: Page) -> dict:
    return await page.evaluate("({broken: isBroken, interactions: interactionsBeforeBreak})")


# ── Разрыв ниточки ───────────────────────────────────────────────────────────


async def test_heat_breaks_string_only_after_minimum_interactions(front_page: Page, front_server_url: str) -> None:
    """Раньше в heat-ветке сравнение было «< 100»: зрители могли сорвать звёздочку только в первые
    100 кликов, дальше — никогда. Шанс 100%: до порога не рвётся, после — рвётся."""
    page = front_page
    await open_overlay(page, front_server_url, break_chance="100")

    for _ in range(101):
        await heat_click(page)
    assert await heat_state(page) == {"broken": False, "interactions": 101}

    await heat_click(page)
    assert (await heat_state(page))["broken"] is True


async def test_zero_chance_never_breaks(front_page: Page, front_server_url: str) -> None:
    page = front_page
    await open_overlay(page, front_server_url, break_chance="0")

    for _ in range(150):
        await heat_click(page)

    assert await heat_state(page) == {"broken": False, "interactions": 150}


# ── Фигуры ───────────────────────────────────────────────────────────────────


async def test_builtin_figures_change_drawing(front_page: Page, front_server_url: str) -> None:
    page = front_page
    snapshots = {}
    for figure in ("star", "ball", "heart"):
        await open_overlay(page, front_server_url, image=figure, size="64", length="0.1")
        await page.wait_for_timeout(600)  # ниточка успокаивается
        # Фигура нарисована под центром (там ниточки уже нет) и отличается от остальных.
        assert (await pixel(page, 0, 0.3))[3] > 0, figure
        snapshots[figure] = await snapshot(page)

    assert len(set(snapshots.values())) == 3


async def test_figure_is_centered_on_string_end(front_page: Page, front_server_url: str) -> None:
    """Все фигуры цепляются за центр: шар радиуса SIZE закрашен до конца ниточки и не дальше."""
    page = front_page
    await open_overlay(page, front_server_url, image="ball", size="64", length="0.1")
    await page.wait_for_timeout(600)

    assert (await pixel(page, 0.9, 0))[3] == 255
    # Свечение фигуры гаснет в пределах своего радиуса — далеко за краем шарика канвас пуст.
    assert (await pixel(page, 1.6, 0))[3] == 0


async def figure_top_vs_string(page: Page) -> dict:
    """Куда смотрит верх фигуры относительно нити: ``off`` — синус угла между направлением
    «верх фигуры» и направлением «конец нити → точка подвеса» (0 = вдоль нити), ``along`` —
    их скалярное произведение (> 0 = к подвесу, а не от него)."""
    return await page.evaluate(
        """() => {
            const a = figureAngle();
            const prev = points[points.length - 2];
            // Верх фигуры — локально (0, -1), после ctx.rotate(a) направлен в (sin a, -cos a).
            const top = {x: Math.sin(a), y: -Math.cos(a)};
            const dx = prev.x - starPoint.x, dy = prev.y - starPoint.y;
            const length = Math.hypot(dx, dy);
            return {
                off: Math.abs(dx * top.y - dy * top.x) / length,
                along: (dx * top.x + dy * top.y) / length,
            };
        }"""
    )


async def test_figure_tilts_with_string(front_page: Page, front_server_url: str) -> None:
    """Верх фигуры смотрит вдоль последнего сегмента нити — к точке подвеса, а не от неё
    (знак угла: звезда, качнувшаяся вправо, наклоняется верхом влево, за ниточкой)."""
    page = front_page
    await open_overlay(page, front_server_url, image="star", size="32", length="0.2")
    await page.wait_for_timeout(600)
    assert abs(await page.evaluate("figureAngle()")) < 0.01

    await heat_click(page, x=0.1, y=0.5)  # клик слева: звёздочку толкает вправо
    await page.wait_for_function("Math.abs(figureAngle()) > 0.1")

    assert await page.evaluate("starPoint.x > points[points.length - 2].x")  # конец нити правее подвеса
    assert await page.evaluate("figureAngle()") < -0.02
    geometry = await figure_top_vs_string(page)
    assert geometry["off"] < 0.01  # вдоль нити
    assert geometry["along"] > 0.9  # к подвесу


# ── Своя картинка ────────────────────────────────────────────────────────────


async def test_custom_image_is_loaded_and_drawn(front_page: Page, front_server_url: str) -> None:
    page = front_page
    requested: list[str] = []
    page.on("request", lambda request: requested.append(request.url))
    first = api_mocks.STAR_IMAGE_IDS[0]  # красный шарик

    await open_overlay(page, front_server_url, image=first, size="64", length="0.1")
    await page.wait_for_function("sprite !== null")
    await page.wait_for_timeout(100)  # первый кадр с картинкой

    assert any(url.endswith(f"/files/star-images/{first}") for url in requested)
    red, green, blue, alpha = await pixel(page, 0, 0.3)
    assert alpha > 0
    assert red > green  # красная картинка, а не жёлтая звёздочка
    assert red > blue


async def test_animated_image_cycles_frames(front_page: Page, front_server_url: str) -> None:
    """Гифка декодируется кадрами (ImageDecoder): сердце меняет цвет каждые 300 мс."""
    page = front_page
    animated = api_mocks.STAR_IMAGE_IDS[2]
    await open_overlay(page, front_server_url, image=animated, size="64", length="0.1")
    await page.wait_for_function("sprite !== null && sprite.frames.length === 2")
    await page.wait_for_timeout(100)

    # Фаза цикла произвольная: за 800 мс оба кадра (синее и розовое сердце) обязаны побывать на канвасе.
    samples = []
    for _ in range(8):
        samples.append(tuple((await pixel(page, 0, 0.3))[:3]))
        await page.wait_for_timeout(100)

    assert set(samples) == {(80, 160, 255), (255, 80, 160)}


async def test_missing_image_falls_back_to_star(front_page: Page, front_server_url: str) -> None:
    """Картинку удалили (404): оверлей рисует дефолтную жёлтую звёздочку, а не пустоту."""
    page = front_page
    expect_console_error(page, "404")

    await open_overlay(page, front_server_url, image=DELETED_IMAGE, size="64", length="0.1")
    await page.wait_for_function("spriteFailed === true")
    await page.wait_for_timeout(100)

    red, green, blue, alpha = await pixel(page, 0, 0.3)
    assert alpha == 255
    assert green > 150  # COLOR = #ffd45a; у красной картинки зелёный канал низкий
    assert blue < 150


async def test_failed_webcodecs_decode_falls_back_to_static_from_single_request(
    front_page: Page, front_server_url: str
) -> None:
    """ImageDecoder есть, но декод не удался: статичный первый кадр собирается из уже скачанных
    байт — файл не запрашивается второй раз (раньше фолбэк грузил его через <img> заново)."""
    page = front_page
    requested: list[str] = []
    page.on("request", lambda request: requested.append(request.url))
    await page.add_init_script("window.ImageDecoder = class { constructor() { throw new Error('no webcodecs'); } };")
    first = api_mocks.STAR_IMAGE_IDS[0]  # красный шарик

    await open_overlay(page, front_server_url, image=first, size="64", length="0.1")
    await page.wait_for_function("sprite !== null && sprite.total === 0")  # статичный спрайт
    await page.wait_for_timeout(100)

    red, green, blue, alpha = await pixel(page, 0, 0.3)
    assert alpha > 0
    assert red > green
    assert len([url for url in requested if url.endswith(f"/files/star-images/{first}")]) == 1
