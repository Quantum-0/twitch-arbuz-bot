import json
import logging
from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

import sqlalchemy as sa
from dependency_injector.wiring import Provide, inject
from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, Security, UploadFile
from httpx import HTTPStatusError
from jwt import DecodeError
from memealerts.types.exceptions import MATokenExpiredError
from memealerts.types.models import Current
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload
from starlette.responses import JSONResponse
from twitchAPI.object.api import CustomReward
from twitchAPI.type import TwitchAPIException, TwitchResourceNotFound

from container import Container
from database.models import CharacterInfo, TTSSettings, User
from dependencies import get_db
from routers.api.user.achievements import router as achievements_router
from routers.api.user.balance import router as balance_router
from routers.api.user.checks import router as checks_router
from routers.api.user.consent import router as consent_router
from routers.api.user.eventsub import router as eventsub_overlay_router
from routers.api.user.likes import router as likes_router
from routers.api.user.memealerts import router as memealerts_router
from routers.api.user.overlay import router as overlay_router
from routers.api.user.rewards import router as rewards_router
from routers.api.user.riot import router as riot_router
from routers.api.user.search import router as search_router
from routers.api.user.staff import router as staff_router
from routers.api.user.stats import router as stats_router
from routers.api.user.steam import router as steam_router
from routers.api.user.streamers import router as streamers_router
from routers.api.user.telegram import router as telegram_router
from routers.helpers import enforce_rate_limit
from routers.security_helpers import streamer_by_overlay_secret, user_auth
from schemas.api import (
    BoolResponseSchema,
    TTSExternalSpeechSchema,
    TTSPermissionsSchema,
    TTSSettingsUpdateSchema,
    UpdateMemealertsCoinsSchema,
    UpdateSettingsForm,
    UUIDResponseSchema,
)
from schemas.enums import FileStorageDir
from services.cache import Cache
from services.memes import MemealertsService
from services.moderation import ModerationService
from services.riot_integration import RiotIntegrationService
from services.s3 import FileStorage
from services.sse_manager import SSEManager
from services.stickers import StickersService
from services.twitch_token_service import TwitchTokenExpiredError
from twitch.chat.bot import ChatBot
from twitch.client.twitch import Twitch
from utils.enums import SSEChannel
from utils.memes import token_expires_in_days
from utils.reference_moderation import ensure_reference_upload_allowed, is_reference_admin
from utils.stickers_query import build_stickers_query, serialize_sticker_rows
from utils.tts import ensure_tts_settings

logger = logging.getLogger(__name__)

# Ответ для случаев, когда user-токен Twitch безвозвратно невалиден (refresh отозван).
_REAUTH_ERROR = {"title": "Ошибка", "message": "Токен Twitch недействителен. Выйдите из аккаунта и войдите снова."}


async def _create_reward_or_response(
    twitch: Twitch, user: User, title: str, cost: int, prompt: str
) -> CustomReward | JSONResponse:
    try:
        return await twitch.create_reward(user, title, cost, prompt, is_user_input_required=True)
    except TwitchTokenExpiredError:
        return JSONResponse(_REAUTH_ERROR, 400)
    except TwitchAPIException as exc:
        if "CREATE_CUSTOM_REWARD_DUPLICATE_REWARD" in str(exc):
            return JSONResponse({"title": "Ошибка", "message": "Награда уже существует."}, 400)
        if "CREATE_CUSTOM_REWARD_TOO_MANY_REWARDS" in str(exc):
            return JSONResponse({"title": "Ошибка", "message": "Слишком много наград на канале."}, 400)
        return JSONResponse({"title": "Ошибка", "message": str(exc)}, 400)


async def _delete_reward_or_response(twitch: Twitch, user: User, reward_id: UUID | str | None) -> JSONResponse | None:
    try:
        if reward_id is not None:
            await twitch.delete_reward(user, reward_id)
    except TwitchResourceNotFound:
        pass
    except TwitchTokenExpiredError:
        return JSONResponse(_REAUTH_ERROR, 400)
    return None


router = APIRouter(prefix="/user", tags=["User API"])

router.include_router(checks_router)
router.include_router(consent_router)
router.include_router(balance_router)
router.include_router(achievements_router)
router.include_router(likes_router)
router.include_router(memealerts_router)
router.include_router(overlay_router)
router.include_router(eventsub_overlay_router)
router.include_router(rewards_router)
router.include_router(search_router)
router.include_router(streamers_router)
router.include_router(stats_router)
router.include_router(staff_router)
router.include_router(steam_router)
router.include_router(telegram_router)
router.include_router(riot_router)


@router.get(
    "/not-shown-sticker-id",
)
@inject
async def get_not_shown_sticker_id(
    channel: int,
    stickers: Annotated[StickersService, Depends(Provide[Container.stickers_service])],
) -> UUIDResponseSchema:
    """Неотображённый стикер канала — догоняющий опрос оверлея ИИ-стикеров (imggen.html).

    Публичный, как и SSE-канал ``ai-sticker``: ссылки оверлея в OBS заведены без секрета,
    и его проверка остановила бы показ стикеров у уже подключённых стримеров.
    """
    if unshown := await stickers.get_unshown(channel):
        return UUIDResponseSchema(id=unshown)
    raise HTTPException(404, "No stickers are not shown")


# Кнопки док-панели словотрона: каждое нажатие — сообщение бота в чат канала,
# поэтому лимит на канал, а при недоступном Redis — отказ (503), не пропуск.
_SLOVOTRON_TIP_LIMIT_PER_MIN = 10
_SLOVOTRON_RESTART_LIMIT_PER_MIN = 3


async def _check_slovotron_button_limit(cache: Cache, streamer: User, button: str, limit_per_min: int) -> None:
    if not await enforce_rate_limit(
        cache, f"slovotron_button:{streamer.twitch_id}:{button}", limit=limit_per_min, window_s=60
    ):
        raise HTTPException(429, "Too many requests")


@router.post("/slovotron/tip", status_code=204)
@inject
async def slovotron_tip(
    streamer: Annotated[User, Depends(streamer_by_overlay_secret)],
    chat_bot: Annotated[ChatBot, Depends(Provide[Container.chat_bot])],
    cache: Annotated[Cache, Depends(Provide[Container.cache])],
):
    """Кнопка «Подсказка» док-панели словотрона: бот пишет ``!подсказка`` в чат.

    Вызывается из OBS без сессии — по заголовку ``X-Overlay-Secret`` канала:
    без секрета 401, с чужим 403, чаще лимита 429.
    """
    await _check_slovotron_button_limit(cache, streamer, "tip", _SLOVOTRON_TIP_LIMIT_PER_MIN)
    await chat_bot.send_message(streamer, "!подсказка")


@router.post("/slovotron/restart", status_code=204)
@inject
async def slovotron_restart(
    streamer: Annotated[User, Depends(streamer_by_overlay_secret)],
    chat_bot: Annotated[ChatBot, Depends(Provide[Container.chat_bot])],
    cache: Annotated[Cache, Depends(Provide[Container.cache])],
):
    """Кнопка «Рестарт» док-панели словотрона: бот пишет ``!словотрон-рестарт`` в чат.

    Авторизация и лимит — как у ``slovotron_tip``.
    """
    await _check_slovotron_button_limit(cache, streamer, "restart", _SLOVOTRON_RESTART_LIMIT_PER_MIN)
    await chat_bot.send_message(streamer, "!словотрон-рестарт")


@router.get("/install-heat")
@inject
async def install_heat(
    twitch: Annotated[Twitch, Depends(Provide[Container.twitch])],
    user: Annotated[User, Security(user_auth)],
) -> BoolResponseSchema:
    try:
        await twitch.install_heat_ext(user)
    except TwitchTokenExpiredError:
        return JSONResponse(_REAUTH_ERROR, 400)  # type: ignore[return-value]
    return BoolResponseSchema(result=True)


def _riot_settings_error(data: UpdateSettingsForm, user: User) -> JSONResponse | None:
    """Команды Riot — закрытая бета и только при привязанном аккаунте (docs/riot.md)."""
    if not any(field.startswith("enable_riot_") and getattr(data, field) for field in data.model_fields_set):
        return None
    if not RiotIntegrationService.in_beta(user.login_name):
        return JSONResponse({"title": "Недоступно", "message": "Интеграция Riot пока в закрытом тесте."}, 403)
    if user.riot is None:
        return JSONResponse(
            {"title": "Нужен Riot-аккаунт", "message": "Сначала привяжите Riot-аккаунт в разделе «Другие настройки»."},
            400,
        )
    return None


@router.post("/update_settings")
@inject
async def update_settings(
    data: Annotated[UpdateSettingsForm, Form()],
    chat_bot: Annotated[ChatBot, Depends(Provide[Container.chat_bot])],
    db: Annotated[AsyncSession, Depends(get_db)],
    twitch: Annotated[Twitch, Depends(Provide[Container.twitch])],
    user: Annotated[Any, Security(user_auth)],
):
    riot_error = _riot_settings_error(data, user)
    if riot_error is not None:
        return riot_error
    for field in data.model_fields_set:
        value = getattr(data, field)
        if value is not None:
            setattr(user.settings, field, value)

    await db.commit()
    await db.refresh(user.settings)

    await chat_bot.update_bot_channels()

    if data.enable_shoutout_on_raid is not None:
        if data.enable_shoutout_on_raid is True:
            try:
                await twitch.subscribe_raid(user)
            except HTTPStatusError as exc:
                if exc.response.status_code == 409:
                    return JSONResponse(
                        {
                            "title": "Ошибка",
                            "message": "Подписка на уведомления о рейдах уже существует.",
                        },
                        409,
                    )
                raise
        elif data.enable_shoutout_on_raid is False:
            await twitch.unsubscribe_raid(user=user)

    return JSONResponse({"title": "Сохранено", "message": "Настройки успешно обновлены."}, 200)


@router.post("/memealerts/coins")
async def update_memealert_coins(
    db: Annotated[AsyncSession, Depends(get_db)],
    data: UpdateMemealertsCoinsSchema,
    user: Annotated[Any, Security(user_auth)],
):
    user.memealerts.coins_for_reward = data.count
    await db.commit()
    return JSONResponse(
        {
            "title": "Сохранено",
            "message": "Количество выдаваемых мемкоинов за награду обновлено.",
        },
        200,
    )


async def _authorize_memealerts(
    raw_token: str | None, memealerts: MemealertsService
) -> tuple[str, Current] | JSONResponse:
    if not raw_token:
        return JSONResponse({"title": "Ошибка", "message": "Ключ не передан."}, 422)
    token = raw_token.strip().replace("Bearer", "").strip()
    try:
        await token_expires_in_days(token)
    except (MATokenExpiredError, DecodeError):
        return JSONResponse(
            {
                "title": "Невалидный токен",
                "message": "Токен, который вы используете - не является валидным. Попробуйте скопировать токен заново.",
            },
            400,
        )
    try:
        return token, await memealerts.get_current(token)
    except Exception:
        logger.warning("Error authorization on MA", exc_info=True)
        return JSONResponse(
            {
                "title": "Ошибка",
                "message": "Ошибка авторизации пользователя через токен.\nПроверьте корректность скопированного токена.\nЕсли не помогает - попробуйте переавторизоваться на мемалёртсе.",
            },
            400,
        )


async def _sync_memealerts_channel_settings(
    user: User, memealerts_user: Current, memealerts_token: str, memealerts: MemealertsService
) -> None:
    channel = memealerts_user.channel
    if not channel:
        return
    user.settings.memealerts_link = channel.unique_link  # type: ignore[assignment]
    if channel.currency_name_declensions:
        # Пишем только автоматические ma_*-поля: пользовательские override не трогаем.
        user.memealerts.ma_memecoin_name_genitive = channel.currency_name_declensions.genitive  # 2 мемкоина
        user.memealerts.ma_memecoin_name_accusative = channel.currency_name_declensions.accusative  # 1 мемкоин
        if channel.currency_name_declensions.multiple:
            user.memealerts.ma_memecoin_name_genitive_multiple = (
                channel.currency_name_declensions.multiple.genitive
            )  # 5 мемкоинов
            user.memealerts.ma_memecoin_name_accusative_multiple = (
                channel.currency_name_declensions.multiple.accusative
            )  # Получить мемкоины

    if channel.disable_stickers is True:
        try:
            await memealerts.enable_stickers(memealerts_token)
        except Exception:
            logger.warning("Failed to enable stickers on Memealerts", exc_info=True)
    if channel.welcome_bonus_enabled is False:
        try:
            await memealerts.enable_welcome_bonus(memealerts_token)
        except Exception:
            logger.warning("Failed to enable welcome bonus on Memealerts", exc_info=True)


@router.post("/memealerts", deprecated=True)
@inject
async def setup_memealert(
    db: Annotated[AsyncSession, Depends(get_db)],
    twitch: Annotated[Twitch, Depends(Provide[Container.twitch])],
    memealerts: Annotated[MemealertsService, Depends(Provide[Container.memealerts])],
    user: Annotated[User, Security(user_auth)],
    enable: Annotated[bool, Query()],
    memealerts_token: Annotated[str | None, Form(alias="key")] = None,
    refresh: Annotated[bool, Query()] = False,
):
    reward_id = user.memealerts.memealerts_reward

    if not refresh and enable == bool(reward_id):
        return JSONResponse(
            {
                "title": "Без изменений",
                "message": f"Уже {'включено' if enable else 'выключено'}.",
            },
            208,
        )

    if enable:
        authorized = await _authorize_memealerts(memealerts_token, memealerts)
        if isinstance(authorized, JSONResponse):
            return authorized
        memealerts_token, memealerts_user = authorized
        await _sync_memealerts_channel_settings(user, memealerts_user, memealerts_token, memealerts)

        if refresh:
            user.memealerts.memealerts_token = memealerts_token
            await db.commit()
            await db.refresh(user.memealerts)
            return JSONResponse({"title": "Успешно", "message": "Токен обновлён."}, 200)

        # TODO: валидируем токен, получаем ссылку, достаём из мемалёртса названия коинов
        #  записываем их в бд чтоб при выдаче награды говорить что начислины не коины а {название}
        #  включаем мемы и приветственный бонус, если они выключены (обязательно подписать это в окне в панели управления)
        #  ссылку сохраняем в пользователя, чтоб можно было потом ему ссылку указать в профиле
        #  а как обновлять старые? можно при получении коинов делать в фоне о.о
        reward = await _create_reward_or_response(
            twitch,
            user,
            f"Получить {user.memealerts.memecoin_name_accusative_multiple or 'Мемкоины'}",
            1000,
            "Награда начисляется автомагически. В комментарии к награде обязательно укажи свой полный ник или ID на Memealerts. ОБЯЗАТЕЛЬНО заберите приветственный бонус.",
        )
        if isinstance(reward, JSONResponse):
            return reward

        user.memealerts.memealerts_reward = UUID(reward.id)
        user.memealerts.memealerts_token = memealerts_token
        await db.commit()
        await db.refresh(user.memealerts)
        await twitch.subscribe_reward(user, reward.id)
        return JSONResponse({"title": "Успешно", "message": "Награда создана."}, 201)

    error = await _delete_reward_or_response(twitch, user, reward_id)
    if error is not None:
        return error
    user.memealerts.memealerts_reward = None
    await db.commit()
    await db.refresh(user.memealerts)
    return JSONResponse({"title": "Успешно", "message": "Награда удалена."}, 200)


async def _check_existing_ai_sticker_reward(db: AsyncSession, twitch: Twitch, user: User) -> JSONResponse | None:
    """Проверить существующую награду AI-стикеров: восстановить подписку или сбросить пропавшую."""
    reward_id = user.settings.ai_sticker_reward_id
    try:
        problems = await twitch.validate_reward_subscription(user=user, reward_id=str(reward_id))
    except TwitchTokenExpiredError:
        return JSONResponse(_REAUTH_ERROR, 400)
    if not problems:
        return JSONResponse({"title": "Без изменений", "message": "Уже включено."}, 208)
    if "Награда не найдена" in problems:
        user.settings.ai_sticker_reward_id = None
        await db.commit()
        await db.refresh(user.settings)
        return None
    try:
        await twitch.subscribe_reward(user, reward_id)  # type: ignore[arg-type]  # reward_id: UUID | None проверен выше
    except TwitchTokenExpiredError:
        return JSONResponse(_REAUTH_ERROR, 400)
    except TwitchAPIException as exc:
        return JSONResponse({"title": "Ошибка", "message": str(exc)}, 400)
    return JSONResponse({"title": "Успешно", "message": "Подписка на награду восстановлена."}, 200)


@router.post("/setup-ai-stickers")
@inject
async def setup_ai_stickers(
    db: Annotated[AsyncSession, Depends(get_db)],
    twitch: Annotated[Twitch, Depends(Provide[Container.twitch])],
    user: Annotated[Any, Security(user_auth)],
    enable: Annotated[bool, Query()] = True,
):
    reward_id = user.settings.ai_sticker_reward_id

    if enable:
        if reward_id:
            checked = await _check_existing_ai_sticker_reward(db, twitch, user)
            if checked is not None:
                return checked
    elif not reward_id:
        return JSONResponse({"title": "Без изменений", "message": "Уже выключено."}, 208)

    if enable:
        reward = await _create_reward_or_response(
            twitch,
            user,
            "AI Sticker",
            5000,
            "Введи описание, по которому будет сгенерирован стикер и налеплен стримеру на экран :з",
        )
        if isinstance(reward, JSONResponse):
            return reward

        user.settings.ai_sticker_reward_id = UUID(reward.id)
        await db.commit()
        await db.refresh(user.settings)
        await twitch.subscribe_reward(user, reward.id)
        return JSONResponse({"title": "Успешно", "message": "Награда создана."}, 201)

    error = await _delete_reward_or_response(twitch, user, reward_id)
    if error is not None:
        return error
    user.settings.ai_sticker_reward_id = None
    await db.commit()
    await db.refresh(user.settings)
    return JSONResponse({"title": "Успешно", "message": "Награда удалена."}, 200)


@router.get("/ai-stickers/recent")
async def get_recent_ai_stickers(
    db: Annotated[AsyncSession, Depends(get_db)],
    user: Annotated[User, Security(user_auth)],
    mode: Annotated[Literal["mine", "with_me", "from_me"], Query()] = "mine",
    before: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=30)] = 10,
):
    before_dt: datetime | None = None
    if before:
        try:
            before_dt = datetime.fromisoformat(before)
        except ValueError:
            raise HTTPException(400, "Неверный формат даты для параметра 'before'. Ожидается ISO формат.") from None
    q = build_stickers_query(mode, int(user.twitch_id), user.login_name, before=before_dt, limit=limit)
    rows = (await db.execute(q)).all()
    return serialize_sticker_rows(rows, limit)


async def _read_reference_file(file: UploadFile | None, login: str) -> bytes:
    if file is None or not file.filename:
        return b""
    if file.size is not None and file.size > 10_000_000:
        raise HTTPException(
            status_code=413,
            detail="File is too large. Maximum size is 10 MB.",
        )
    if file.content_type != "image/png":
        raise HTTPException(status_code=415, detail="Invalid file type. Only PNG images are allowed.")

    file_bytes = await file.read()
    if len(file_bytes) < 8 or file_bytes[:8] != b"\x89PNG\r\n\x1a\n":
        raise HTTPException(415, detail="Invalid file type. Only PNG images are allowed.")
    logger.info(f"Reference image from {login} was loaded to server")
    return file_bytes


async def _upsert_character_info(
    session: AsyncSession,
    *,
    target_username: str,
    new_image_id: UUID | None,
    description: str | None,
    has_file: bool,
    admin_upload: bool,
    login: str,
) -> UUID | None:
    """Создать/обновить CharacterInfo; возвращает id старого файла для удаления из S3."""
    result = await session.execute(sa.select(CharacterInfo).where(CharacterInfo.name == target_username))
    existing_info = result.scalar_one_or_none()

    if existing_info:
        logger.info(f"Found already existing character info from {login}")
        session.add(existing_info)
        old_file_id: UUID | None = None
        if has_file:
            if existing_info.file_id:
                old_file_id = existing_info.file_id
            existing_info.file_id = new_image_id
        if description:
            existing_info.description = description
        existing_info.approved = True if admin_upload else None
        existing_info.updated_at = sa.func.now()
        return old_file_id

    session.add(
        CharacterInfo(
            name=target_username,
            description=description,
            file_id=new_image_id,
            # SQL NULL is explicit: plain None would cause SQLAlchemy's
            # Python default (used to trust legacy rows) to insert True.
            approved=True if admin_upload else sa.null(),  # type: ignore[arg-type]
        )
    )
    return None


@router.post("/reference")
@inject
async def upload_reference(
    db_session_factory: Annotated[Callable[[], AsyncSession], Depends(Provide[Container.db_session_factory])],
    s3: Annotated[FileStorage, Depends(Provide[Container.s3])],
    user: Annotated[User, Security(user_auth)],
    file: Annotated[UploadFile | None, File()] = None,
    description: Annotated[str | None, Form()] = None,
    name: str | None = None,
) -> BoolResponseSchema:
    ensure_reference_upload_allowed(user)
    has_file = bool(file and file.filename)
    if not has_file and not (description or "").strip():
        raise HTTPException(status_code=400, detail="Either file or description must be provided.")

    admin_upload = is_reference_admin(user.login_name)
    if name is not None and not admin_upload:
        raise HTTPException(status_code=403, detail="You have no access to upload reference by custom name")

    file_bytes = await _read_reference_file(file, user.login_name)

    target_username = (name or user.login_name).lower()
    new_image_id = uuid4() if has_file else None
    old_file_id_to_delete = None

    async with db_session_factory() as session:
        try:
            old_file_id_to_delete = await _upsert_character_info(
                session,
                target_username=target_username,
                new_image_id=new_image_id,
                description=description,
                has_file=has_file,
                admin_upload=admin_upload,
                login=user.login_name,
            )
            await session.commit()
        except Exception as err:
            await session.rollback()
            raise HTTPException(status_code=500, detail="Database error occurred.") from err
    logger.info(f"Character info from {user.login_name} saved to db")

    if has_file and new_image_id:
        try:
            await s3.put_object(f"{FileStorageDir.REFS}/{new_image_id}.png", file_bytes)
            logger.info(f"Reference image from {user.login_name} uploaded to s3 successfully")
        except Exception as err:
            logger.critical(
                "Failed to upload S3 reference user=%s image_id=%s",
                user.login_name,
                new_image_id,
                exc_info=err,
            )
            raise HTTPException(status_code=500, detail="File saved to DB, but failed to upload to storage.") from err

    if old_file_id_to_delete:
        try:
            await s3.delete_object(f"{FileStorageDir.REFS}/{old_file_id_to_delete}.png")
            logger.info(f"Old reference image from {user.login_name} deleted from s3 successfully")
        except Exception as e:
            logger.error(f"Warning: Failed to delete old file {old_file_id_to_delete} from S3: {e}", exc_info=True)

    return BoolResponseSchema(result=True)


# ── TTS ──────────────────────────────────────────────────────────────────────


async def _check_existing_tts_reward(
    db: AsyncSession, twitch: Twitch, user: User, tts: TTSSettings
) -> JSONResponse | None:
    """Проверить существующую TTS-награду: восстановить или сбросить пропавшую."""
    reward_id = tts.tts_reward_id
    try:
        problems = await twitch.validate_reward_subscription(user=user, reward_id=str(reward_id))
    except TwitchTokenExpiredError:
        return JSONResponse(_REAUTH_ERROR, 400)
    if not problems:
        return JSONResponse({"title": "Без изменений", "message": "Награда уже включена."}, 208)
    if "Награда не найдена" in problems:
        tts.tts_reward_id = None
        await db.commit()
        await db.refresh(tts)
        return None
    try:
        await twitch.update_reward(
            user,
            reward_id,
            is_enabled=True,
            is_user_input_required=True,
            should_redemptions_skip_request_queue=False,
        )
    except TwitchResourceNotFound:
        tts.tts_reward_id = None
        await db.commit()
        await db.refresh(tts)
        return None
    except TwitchTokenExpiredError:
        return JSONResponse(_REAUTH_ERROR, 400)
    except TwitchAPIException as exc:
        return JSONResponse({"title": "Ошибка", "message": str(exc)}, 400)
    return JSONResponse({"title": "Успешно", "message": "Подписка на награду восстановлена."}, 200)


@router.post("/setup-tts")
@inject
async def setup_tts(
    db: Annotated[AsyncSession, Depends(get_db)],
    twitch: Annotated[Twitch, Depends(Provide[Container.twitch])],
    user: Annotated[Any, Security(user_auth)],
    enable: Annotated[bool, Query()] = True,
):
    """Создать/удалить награду TTS за баллы канала."""
    tts = await ensure_tts_settings(db, user)
    reward_id = tts.tts_reward_id

    if enable:
        if reward_id:
            checked = await _check_existing_tts_reward(db, twitch, user, tts)
            if checked is not None:
                return checked
    elif not reward_id:
        return JSONResponse({"title": "Без изменений", "message": "Награда уже выключена."}, 208)

    if enable:
        reward = await _create_reward_or_response(
            twitch,
            user,
            "TTS — озвучить сообщение",
            50,
            "Введи текст, который будет озвучен на стриме через TTS.",
        )
        if isinstance(reward, JSONResponse):
            return reward

        tts.tts_reward_id = UUID(reward.id)
        await db.commit()
        await db.refresh(tts)
        await twitch.subscribe_reward(user, reward.id)
        return JSONResponse({"title": "Успешно", "message": "Награда TTS создана."}, 201)

    error = await _delete_reward_or_response(twitch, user, reward_id)
    if error is not None:
        return error
    tts.tts_reward_id = None
    await db.commit()
    await db.refresh(tts)
    return JSONResponse({"title": "Успешно", "message": "Награда TTS удалена."}, 200)


@router.post("/tts/settings")
async def update_tts_settings(
    db: Annotated[AsyncSession, Depends(get_db)],
    data: TTSSettingsUpdateSchema,
    user: Annotated[Any, Security(user_auth)],
):
    """Обновить скалярные настройки TTS (enabled, model, cooldowns, max_length, read_username)."""
    tts = await ensure_tts_settings(db, user)
    for field in data.model_fields_set:
        value = getattr(data, field)
        if value is not None:
            setattr(tts, field, value)
    await db.commit()
    return JSONResponse({"title": "Сохранено", "message": "Настройки TTS обновлены."}, 200)


@router.post("/tts/permissions")
async def update_tts_permissions(
    db: Annotated[AsyncSession, Depends(get_db)],
    data: TTSPermissionsSchema,
    user: Annotated[Any, Security(user_auth)],
):
    """Обновить матрицу разрешений TTS (roles × triggers). Награда доступна всем, если включена."""
    tts = await ensure_tts_settings(db, user)
    tts.permissions = data.model_dump()
    await db.commit()
    return JSONResponse({"title": "Сохранено", "message": "Матрица разрешений обновлена."}, 200)


@router.post("/tts/reset-key")
async def reset_tts_external_key(
    db: Annotated[AsyncSession, Depends(get_db)],
    user: Annotated[Any, Security(user_auth)],
):
    """Сгенерировать новый внешний ключ для TTS."""
    tts = await ensure_tts_settings(db, user)
    tts.external_key = uuid4().hex
    await db.commit()
    await db.refresh(tts)
    return JSONResponse({"title": "Готово", "message": "Новый ключ сгенерирован.", "key": tts.external_key}, 200)


@router.post("/tts/delete-key")
async def delete_tts_external_key(
    db: Annotated[AsyncSession, Depends(get_db)],
    user: Annotated[Any, Security(user_auth)],
):
    """Удалить внешний ключ для TTS (отозвать доступ внешних интеграций)."""
    tts = await ensure_tts_settings(db, user)
    tts.external_key = None
    await db.commit()
    return JSONResponse({"title": "Готово", "message": "Внешний ключ удалён."}, 200)


async def _tts_external_speech(
    db: AsyncSession,
    ssem: SSEManager,
    moderation: ModerationService,
    key: str,
    payload: TTSExternalSpeechSchema,
    moderate: bool,
) -> JSONResponse:
    """Общее для обоих маршрутов внешнего ключа: ключ = auth, модерация, broadcast.

    Параметр ``moderate`` (default=True) включает серверную модерацию текста — при
    обнаружении запретки возвращаем 422. Если ``moderate=False``, текст отправляется
    в оверлей как есть (для доверенных интеграций).
    """
    stmt = sa.select(User).options(joinedload(User.tts)).where(User.tts.has(external_key=key))
    user = await db.scalar(stmt)
    if user is None or user.tts is None or not user.tts.enabled:
        raise HTTPException(status_code=403, detail="Invalid or disabled TTS key")

    if moderate:
        result = moderation.validate(payload.input)
        if result.is_banned:
            raise HTTPException(
                status_code=422,
                detail=f"Сообщение заблокировано модерацией (найдено: «{result.found_word}»)",
            )

    await ssem.broadcast(
        int(user.twitch_id),
        SSEChannel.TTS,
        json.dumps({"text": payload.input, "model": payload.model or user.tts.model}),
    )
    return JSONResponse({"title": "OK", "message": "Отправлено в оверлей."}, 200)


@router.post("/tts")
@inject
async def tts_external_speech_by_header(
    db: Annotated[AsyncSession, Depends(get_db)],
    ssem: Annotated[SSEManager, Depends(Provide[Container.sse_manager])],
    moderation: Annotated[ModerationService, Depends(Provide[Container.moderation_service])],
    key: Annotated[str, Header(alias="X-TTS-Key")],
    payload: TTSExternalSpeechSchema,
    moderate: Annotated[bool, Query()] = True,
):
    """Озвучить текст внешним ключом (без авторизации Twitch, без проверки ролей).

    Основной вид для сторонних интеграций: ключ — заголовком ``X-TTS-Key``.
    В пути URL он попадал в логи прокси и трейсы.
    """
    return await _tts_external_speech(db, ssem, moderation, key, payload, moderate)


@router.post("/tts/{key}", deprecated=True)
@inject
async def tts_external_speech(
    db: Annotated[AsyncSession, Depends(get_db)],
    ssem: Annotated[SSEManager, Depends(Provide[Container.sse_manager])],
    moderation: Annotated[ModerationService, Depends(Provide[Container.moderation_service])],
    key: str,
    payload: TTSExternalSpeechSchema,
    moderate: Annotated[bool, Query()] = True,
):
    """То же с ключом в пути — устаревший вид, оставлен для сохранённых интеграций.

    Новый адрес — ``POST /api/user/tts`` с заголовком ``X-TTS-Key``.
    """
    return await _tts_external_speech(db, ssem, moderation, key, payload, moderate)
