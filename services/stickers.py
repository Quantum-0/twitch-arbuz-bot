import asyncio
import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from time import monotonic
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from openai import APIStatusError, BadRequestError
from opentelemetry import trace
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from database.models import BalanceOperation, CharacterInfo, GeneratedImage, TwitchUserSettings, User
from schemas.api import StatsType
from schemas.enums import (
    AIReferenceUsagePolicy,
    AIStickerModel,
    BalanceOperationAction,
    BalanceOperationType,
    FileStorageDir,
)
from services.ai import ImageBackground, OpenAIClient
from services.image_resizer import ImageResizer
from services.s3 import FileNotExistError, FileStorage
from services.statistics import StatisticsService
from services.stickers_processor import StickerProcessor

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)

FileID = UUID

# Режим настройки (AIStickerModel) -> имя модели в OpenAI Image API.
AI_STICKER_MODELS: dict[AIStickerModel, str] = {
    AIStickerModel.MINI: "gpt-image-1-mini",
    AIStickerModel.FLARE: "gpt-image-2.5-flare",
    AIStickerModel.SUNBURST: "gpt-image-2.5-sunburst",
}


class RewardRedemptionProcessingError(Exception):
    def __init__(self, chatbot_response: str, cancel_redemption: bool = True):
        self.chatbot_response = chatbot_response
        self.cancel_redemption = cancel_redemption


class NegativeBalanceError(RewardRedemptionProcessingError):
    def __init__(self):
        super().__init__("Закончились денюшки на генерацию картиночек >.< Стример, пополни баланс, пожалуйста!")


class ModerationBlockedException(RewardRedemptionProcessingError):
    def __init__(self, chatbot_response: str | None = None):
        if chatbot_response is None:
            chatbot_response = "Запрос отклонён системой модерации как небезопасный для стрима. Баллы возвращены!"
        super().__init__(chatbot_response)


class CopyrightBlockedError(ModerationBlockedException):
    """Модерационный блок, в промпте найден упоминание защищённого персонажа/франшизы.

    Провайдер (aitunnel/OpenAI) не раскрывает причину блока (текст всегда
    "Your request was rejected by the safety system"), поэтому копирайт-кейс
    определяется эвристикой по промпту — см. ``_mentions_protected_ip``.
    """

    def __init__(self):
        super().__init__(
            "Стикер нарушает авторские права: в запросе упомянут защищённый персонаж или франшиза. Баллы возвращены!"
        )


class AIProviderBudgetExceededError(RewardRedemptionProcessingError):
    def __init__(self):
        super().__init__(
            "Закончился бюджет у провайдера (не ваш), передайте @Quatnum075 чтоб он пополнил баланс, пажаласта"
        )


def _extract_api_message(exc: APIStatusError) -> str:
    body = exc.body
    if isinstance(body, dict):
        if (msg := body.get("message")) is not None:
            return str(msg)
        err = body.get("error")
        if isinstance(err, dict):
            if (msg := err.get("message")) is not None:
                return str(msg)
            return str(err)
        if err is not None:
            return str(err)
    return getattr(exc, "message", None) or str(exc)


_MODERATION_KEYWORDS = ("safety system", "safety_violation", "moderation", "content policy", "content_filter")


def _is_moderation_blocked(exc: BadRequestError) -> bool:
    if exc.type == "image_generation_user_error" and exc.code == "moderation_blocked":
        return True
    text = _extract_api_message(exc).lower()
    return any(kw in text for kw in _MODERATION_KEYWORDS)


# Эвристика копирайт-блоков: известные защищённые персонажи/франшизы (ru + en,
# lowercase substring — матчит словоформы: «шрек/шреком/shrek's»). Провайдер
# не сообщает причину блока, поэтому копирайт детектим по промпту зрителя.
# Список расширяемый: новые кейсы ловим по warning-логам blocked_by_moderation.
_IP_MARKERS: tuple[str, ...] = (
    "шрек",
    "shrek",
    "микки",
    "mickey",
    "дисней",
    "disney",
    "покемон",
    "pokemon",
    "пикачу",
    "pikachu",
    "соник",
    "sonic",
    "марио",
    "mario",
    "наруто",
    "naruto",
    "губка боб",
    "spongebob",
    "бэтмен",
    "batman",
    "супермен",
    "superman",
    "человек-паук",
    "spiderman",
    "spider-man",
    "марвел",
    "marvel",
    "халк",
    "hulk",
    "гоку",
    "goku",
    "hello kitty",
    "винни пух",
    "winnie the pooh",
    "гарри поттер",
    "harry potter",
    "том и джерри",
    "tom and jerry",
    "стич",
    "stitch",
    "миньон",
    "minion",
    "грут",
    "groot",
    "дедпул",
    "deadpool",
    "джокер",
    "joker",
    "звёздные войны",
    "star wars",
    "дарт вейдер",
    "darth vader",
    "йода",
    "yoda",
)


def _mentions_protected_ip(prompt: str) -> str | None:
    lower = prompt.lower()
    for marker in _IP_MARKERS:
        if marker in lower:
            return marker
    return None


class OpenAIBadRequestException(RewardRedemptionProcessingError):
    def __init__(self, exc: BadRequestError):
        super().__init__(f"Ошибка при генерации изображения: {_extract_api_message(exc)}. Баллы возвращены!")


class OpenAIAPIStatusErrorException(RewardRedemptionProcessingError):
    def __init__(self, exc: APIStatusError):
        super().__init__(f"Ошибка при генерации изображения: {_extract_api_message(exc)}. Баллы возвращены!")


class UnknownRedemptionProcessingException(RewardRedemptionProcessingError):
    def __init__(self):
        super().__init__("Неизвестная ошибка. Баллы возвращены!")


class ForeignReferenceNotAllowedError(RewardRedemptionProcessingError):
    """Гейт чужих референсов на канале (deny / with_my_character) либо character-side veto."""


class OwnCharacterRequiredError(RewardRedemptionProcessingError):
    def __init__(self, login: str):
        super().__init__(
            f"На этом канале генерация разрешена только с участием персонажа стримера — "
            f"упомяните @{login} в промпте! Баллы возвращены!"
        )


class CharacterNotFoundError(RewardRedemptionProcessingError):
    def __init__(self, names: list[str]):
        names_str = ", ".join(f"@{n}" for n in names)
        super().__init__(f"Не найден референс персонажа для: {names_str}. Баллы возвращены!")


@dataclass(frozen=True)
class CharacterReference:
    """Референс персонажа: картинка и @ник, под которым она упомянута в промпте.

    Имя и байты держим вместе, а не параллельными списками: порядок референсов задаёт
    и порядок файлов в запросе к провайдеру (services/ai.py), и порядок строк привязки
    в промпте — они обязаны совпадать.
    """

    name: str
    image: bytes


def _reference_binding_sentences(reference_names: Sequence[str]) -> list[str]:
    """Привязка референсов: какая картинка — какой персонаж.

    Модель не видит имена файлов (services/ai.py шлёт их как image_0.png, image_1.png, …)
    и различает картинки только порядком — привязка должна идти текстом промпта и в том же
    порядке, что файлы запроса. Без неё модель угадывает, кто где, и путает роли (TWI-48).

    Пустой список — пустая привязка: по ней же выбирается ветка промпта «с референсами».
    """
    if not reference_names:
        return []
    sentences = [f"Reference image {index} shows @{name}." for index, name in enumerate(reference_names, start=1)]
    sentences.append("Use each reference image only for its own character; never swap characters between roles.")
    return sentences


class StickersService:
    def __init__(
        self,
        ai: OpenAIClient,
        img_resizer: ImageResizer,
        db_session_factory: Callable[[], AsyncSession],
        s3: FileStorage,
        sticker_processor: StickerProcessor,
        statistics: StatisticsService | None = None,
    ) -> None:
        self._ai = ai
        self._resizer = img_resizer
        self._db_session_factory = db_session_factory
        self._s3 = s3
        self._sticker_processor = sticker_processor
        self._statistics = statistics

    @tracer.start_as_current_span("Stickers: Get cached by prompt")
    async def _get_cached_by_prompt(self, prompt: str) -> FileID | None:
        logger.debug("Trying to get cached sticker by prompt")
        async with self._db_session_factory() as session:
            q = (
                sa.select(GeneratedImage)
                .where(sa.func.lower(GeneratedImage.prompt) == prompt.lower())
                .where(GeneratedImage.created_at >= sa.func.now() - sa.text("interval '7 days'"))
                .limit(1)
            )
            cached: GeneratedImage = (await session.execute(q)).scalar_one_or_none()  # type: ignore
            if cached:
                logger.info("Got cached sticker by prompt")
                return cached.file_id
            logger.debug("No cached sticker by prompt found")
            return None

    @tracer.start_as_current_span("Stickers: Generate sticker")
    async def _generate_sticker(
        self, prompt: str, files: list[bytes], model: str, background: ImageBackground | None = None
    ) -> tuple[bytes, float]:
        logger.debug("Generating sticker by prompt")
        try:
            if files:
                image, cost = await self._ai.generate_sticker_by_refs(
                    prompt=prompt, refs=files, model=model, background=background
                )
            else:
                image, cost = await self._ai.generate_sticker(prompt=prompt, model=model, background=background)
        except BadRequestError as exc:
            if _is_moderation_blocked(exc):
                marker = _mentions_protected_ip(prompt)
                # Провайдер не раскрывает причину блока — логируем тело ошибки
                # и промпт, чтобы классифицировать кейс (копирайт / safety).
                logger.warning(
                    "Sticker generation blocked by AI provider moderation: "
                    "provider_error=%r matched_ip_marker=%r prompt=%r",
                    _extract_api_message(exc),
                    marker,
                    prompt,
                )
                if marker is not None:
                    raise CopyrightBlockedError from exc
                raise ModerationBlockedException from exc
            raise OpenAIBadRequestException(exc) from exc
        except APIStatusError as exc:
            if exc.status_code == 402:
                logger.error("No money Q_Q", exc_info=True)
                raise AIProviderBudgetExceededError from exc
            logger.warning("4XX while generating image", exc_info=True)
            raise OpenAIAPIStatusErrorException(exc) from exc
        except Exception as exc:
            raise UnknownRedemptionProcessingException from exc
        logger.debug("Success sticker generation. Spend: %s", cost)
        return image, cost

    @tracer.start_as_current_span("Stickers: Save to S3")
    async def _save_to_s3(self, file_id: FileID, data: bytes):
        logger.debug("Saving sticker to s3")
        await self._s3.put_object(f"{FileStorageDir.AI_GENERATED_STICKER}/{file_id}.png", data)

    @tracer.start_as_current_span("Stickers: Save to DB")
    async def _save_to_db(self, file_id: FileID, prompt: str, chatter: str, channel: User, cost: float):
        logger.debug("Saving sticker to database")
        delta = Decimal(cost * settings.ai.cost_multiplier + settings.ai.cost_single_call)
        async with self._db_session_factory() as session, session.begin():
            locked = (
                await session.execute(sa.select(User).where(User.id == channel.id).with_for_update())
            ).scalar_one()
            session.add(
                GeneratedImage(
                    prompt=prompt,
                    by_chatter=chatter,
                    on_channel=int(channel.twitch_id),
                    cost=cost,
                    file_id=file_id,
                )
            )
            locked.total_spent += delta
            # История операций по балансу: delta уже включает наценку сервиса
            session.add(
                BalanceOperation(
                    twitch_id=channel.twitch_id,
                    type=BalanceOperationType.SPEND,
                    action=BalanceOperationAction.AI_STICKER,
                    amount=delta,
                    balance_after=locked.total_deposited - locked.total_spent,
                    details={"prompt": prompt, "chatter": chatter, "file_id": str(file_id)},
                )
            )
            await session.commit()

    @tracer.start_as_current_span("Stickers: Handle refs from prompt")
    async def _handle_refs_from_prompt(
        self, prompt: str, channel: User
    ) -> tuple[dict[str, str], list[CharacterReference]]:
        """
        Ищем в промпте указания пользователей, заменяем их на файлы или подробные текстовые описания.
        Референсы идут по первому упоминанию в тексте — их порядок задаёт и порядок файлов
        в запросе к провайдеру, и порядок привязки в промпте ([Reference Images]; для mini —
        те же фразы одной строкой).
        Применяются два ортогональных гейта:
          A) channel-side: channel.settings.ai_reference_usage_policy гейтит ЧУЖИХ персонажей на канале.
          B) character-side: ai_reference_allow_on_other_channels владельца персонажа (только если @name
             маппится на реального User; кастомные референсы без владельца разрешены).
        Собственный персонаж владельца канала на своём канале всегда разрешён.
        """
        # lower-ник -> первое написание в тексте; порядок вставки = порядок упоминаний.
        # set не годится: он теряет порядок, и референсы уходили провайдеру вперемешку.
        mentions: dict[str, str] = {}
        for name in re.findall(r"@(\w+)", prompt):
            mentions.setdefault(name.lower(), name)
        if not mentions:
            return {}, []

        async with self._db_session_factory() as session:
            q = (
                sa.select(CharacterInfo, User.login_name, TwitchUserSettings.ai_reference_allow_on_other_channels)
                .outerjoin(User, sa.func.lower(User.login_name) == CharacterInfo.name)
                .outerjoin(TwitchUserSettings, TwitchUserSettings.user_id == User.id)
                .where(CharacterInfo.name.in_(list(mentions)))
                .where(CharacterInfo.approved.is_(True))
            )
            rows = (await session.execute(q)).all()

        # Порядок строк из БД произвольный (запрос без ORDER BY) — сортируем по первому упоминанию
        mention_order = {lower: index for index, lower in enumerate(mentions)}
        rows = sorted(rows, key=lambda row: mention_order.get(row[0].name.lower(), len(mention_order)))

        descriptions: dict[str, str] = {}
        reference_files: list[tuple[str, UUID]] = []

        channel_name = channel.login_name.lower()
        channel_is_mentioned = channel_name in mentions
        channel_policy = channel.settings.ai_reference_usage_policy

        for char, owner_login, allow_on_other_channels in rows:
            name_in_db = char.name.lower()
            is_channel_owner = name_in_db == channel_name
            original_name = mentions.get(name_in_db, char.name)

            if not is_channel_owner:
                # Гейт A — channel-side политика владельца канала.
                if channel_policy == AIReferenceUsagePolicy.DENY:
                    raise ForeignReferenceNotAllowedError("Стример запретил генерацию стикеров с чужими персонажами")
                if channel_policy == AIReferenceUsagePolicy.WITH_MY_CHARACTER and not channel_is_mentioned:
                    raise ForeignReferenceNotAllowedError(
                        "Стример запретил генерировать на своём канале стикеры с другими стримерами, "
                        "без участия стримера в стикере"
                    )

                # Гейт B — character-side: владелец персонажа разрешил себя у других?
                # Если @name не маппится на реального User (кастомный референс) — разрешено.
                if owner_login is not None and not allow_on_other_channels:
                    raise ForeignReferenceNotAllowedError(
                        f"Пользователь @{original_name} не разрешил генерировать стикеры с ним на чужих каналах."
                    )

            if char.description:
                descriptions[original_name] = char.description

            if char.file_id:
                reference_files.append((original_name, char.file_id))

        self._check_missing_references(set(mentions.values()), set(mentions), rows)

        # Качаем после всех гейтов: выше они кидают исключения, и незапущенные корутины утекли бы
        references = await asyncio.gather(*(self._load_reference(name, file_id) for name, file_id in reference_files))
        return descriptions, references

    async def _load_reference(self, name: str, file_id: UUID) -> CharacterReference:
        return CharacterReference(name=name, image=await self._s3.get_object(f"{FileStorageDir.REFS}/{file_id}.png"))

    @staticmethod
    def _check_missing_references(found_names: set[str], search_names: set[str], rows: Any) -> None:
        found_in_db = {char.name.lower() for char, _, _ in rows}
        not_found_lower = search_names - found_in_db
        if not_found_lower:
            missing = sorted((n for n in found_names if n.lower() in not_found_lower), key=str.lower)
            raise CharacterNotFoundError(missing)

    async def _prepare_final_prompt(
        self,
        prompt: str,
        characters: dict[str, str],
        reference_names: list[str],
        transparent_background: bool = False,
    ) -> str:
        """reference_names — персонажи приложенных референсов в порядке файлов запроса (см. CharacterReference)."""
        reference_binding = _reference_binding_sentences(reference_names)

        # Пропмт для дешёвой модели (gpt-image-1-mini)
        if transparent_background:
            if characters:
                descriptions_str = "\n\nCharacter descriptions:\n" + "\n".join(
                    [f"- *@{name}*: {description}" for name, description in characters.items()]
                )
            else:
                descriptions_str = ""

            if reference_binding:
                return (
                    f"Generate an image of drawn in cartoon style `{prompt}` with transparent background "
                    f"and the white outline like a sticker.\n\n"
                    f"{' '.join(reference_binding)}"
                    f"{descriptions_str}\n\nThe appearance of the characters in the attached files"
                )
            return f"Image of drawn in cartoon style `{prompt}` with transparent background and the white outline like a sticker.{descriptions_str}"

        # Инструкция для моделей gpt-image-2.5-* (нативная прозрачность через
        # background=transparent; обводку и тень рисует наша пост-обработка)
        if characters:
            descriptions_str = (
                "\n\n[Character Definitions]\n"
                "The following definitions describe the canonical appearance of the characters. "
                "These descriptions override any assumptions made by the model. "
                "Preserve the described appearance exactly unless the prompt explicitly requests a temporary costume, "
                "facial expression, pose, or other non-permanent change.\n\n"
                + "\n".join(f"@{name}:\n{description}" for name, description in characters.items())
            )
        else:
            descriptions_str = ""

        reference_images_str = ""
        if reference_binding:
            reference_images_str = "\n\n[Reference Images]\n" + "\n".join(reference_binding)

        bg_instruction = (
            "The entire background must be fully transparent (alpha = 0). "
            "Do not render any background color, texture, pattern or scenery — "
            "only the characters (and explicitly requested objects) on a fully transparent background, "
            "suitable for use as a die-cut sticker. "
            "Do not add any outline, border, glow, or frame around the characters — "
            "it will be added in post-processing."
        )

        character_rules = (
            "[Character Rule]\n"
            "Each attached reference image defines ONLY the identity and appearance of its own character, "
            "not the final illustration. Preserve each character's design exactly, including species, "
            "body proportions, facial features, hairstyle, colors, markings, clothing, accessories, "
            "tail, ears, and any other distinctive traits.\n\n"
            "Never copy or imitate the pose, body position, composition, camera angle, framing, "
            "lighting, facial expression, or scene layout from the reference images. "
            "If the prompt does not explicitly specify a pose, invent a new natural pose that fits "
            "the requested situation. The final image should look like a completely new illustration "
            "of the same characters, not a traced, edited, or slightly modified version of the reference images."
        )

        composition_rules = (
            "[Composition Rule]\n"
            "The final image is intended to be used as a die-cut sticker.\n\n"
            "By default, generate only the characters mentioned in the prompt, "
            "with no surrounding scenery or decorative objects.\n\n"
            "If—and only if—the user's prompt explicitly requests environmental elements "
            "(for example: 'in a forest', 'on a beach', 'inside a bed', 'surrounded by flowers', "
            "'in front of a giant spaceship'), include only those requested elements.\n\n"
            "Do NOT generate a full rectangular background or a complete scene. "
            "Instead, make the environment part of the sticker itself, surrounding or supporting "
            "the characters while leaving transparent space around the outside. "
            "The characters and any requested objects should together form a single cut-out composition "
            "suitable for a sticker."
        )

        if reference_binding:
            return (
                f"A high-quality cartoon illustration depicting: `{prompt}`. "
                f"{reference_images_str}"
                f"{descriptions_str}\n\n"
                f"{character_rules}\n\n"
                f"{composition_rules}\n\n"
                f"[Background Rule]\n"
                f"{bg_instruction}"
            )

        return (
            f"A high-quality cartoon illustration depicting: `{prompt}`. "
            f"The final image is intended to be used as a die-cut sticker. "
            f"By default, generate only the characters mentioned in the prompt, "
            f"with no surrounding scenery or decorative objects. "
            f"If the user's prompt explicitly requests environmental elements, include only those requested elements "
            f"as part of the sticker composition rather than generating a full rectangular background."
            f"{descriptions_str}\n\n"
            f"[Background Rule]\n"
            f"{bg_instruction}"
        )

    @tracer.start_as_current_span("Stickers: Build sticker")
    async def build_sticker(
        self, channel: User, prompt: str, chatter: str
    ) -> FileID:  # success: bool + file_id + error (for chat)
        """
        Принимаем запрос на генерацию стикера из дёрнутой награды
        :return: ID файла
        """
        file_id: FileID

        if channel.settings.ai_require_own_character:
            mentioned = {n.lower() for n in re.findall(r"@(\w+)", prompt)}
            if channel.login_name.lower() not in mentioned:
                raise OwnCharacterRequiredError(channel.login_name)

        if not re.search(r"@\w", prompt):
            if cached_file_id := await self._get_cached_by_prompt(prompt):
                return cached_file_id

        if channel.balance <= 0:
            raise NegativeBalanceError

        try:
            sticker_setting = AIStickerModel(channel.settings.ai_sticker_model)
        except ValueError:
            # Легаси-значение (например, "quality" до миграции) -> flare
            logger.warning("Unknown ai_sticker_model %r, falling back to flare", channel.settings.ai_sticker_model)
            sticker_setting = AIStickerModel.FLARE
        use_mini_model = sticker_setting == AIStickerModel.MINI
        model = AI_STICKER_MODELS[sticker_setting]
        # 2.5-модели поддерживают нативную прозрачность (background=transparent);
        # mini рисует прозрачный фон по промпту, параметр ей не нужен.
        background: ImageBackground | None = None if use_mini_model else "transparent"
        characters, references = await self._handle_refs_from_prompt(prompt, channel)
        prompt_for_call = await self._prepare_final_prompt(
            prompt,
            characters,
            reference_names=[reference.name for reference in references],
            transparent_background=use_mini_model,
        )
        image, cost = await self._generate_sticker(
            prompt_for_call,
            files=[reference.image for reference in references],
            model=model,
            background=background,
        )
        file_id = uuid4()
        resized_image = await self._resizer.resize(image)
        # Пост-обработка (обводка/тень по альфа-каналу) выполняется для 2.5-моделей;
        # для mini-модели пост-обработка пропускается (transparent bg уже в модели).
        if use_mini_model:
            sticker = resized_image
        else:
            pp_start = monotonic()
            try:
                sticker = await self._sticker_processor.outline(resized_image)
            finally:
                if self._statistics is not None:
                    elapsed_ms = int((monotonic() - pp_start) * 1000)
                    self._statistics.inc_timing(
                        StatsType.AI_STICKER_PROCESSING_TIME,
                        subtype="post_processing",
                        value_ms=elapsed_ms,
                    )
        await self._save_to_s3(file_id, data=sticker)
        await self._save_to_db(file_id, prompt, chatter, channel, cost)
        return file_id

    async def get_unshown(self, channel: int) -> FileID | None:
        """
        Запрос неотображённых стикеров
        :param channel:
        :return:
        """
        logger.debug("Check for unshown stickers")
        q = (
            sa.select(GeneratedImage)
            .where(GeneratedImage.on_channel == channel)
            .where(GeneratedImage.shown_at.is_(None))
            .order_by(GeneratedImage.created_at.desc())
            .limit(1)
        )
        async with self._db_session_factory() as session:
            img: GeneratedImage = (await session.execute(q)).scalar_one_or_none()  # type: ignore
            if img and img.file_id.int != 0:
                logger.debug("Send unshown sticker to user")
                return img.file_id
        return None

    async def get_sticker(self, file_id: FileID, mark_as_viewed: bool = False) -> bytes | None:
        """
        Получение байтов стикера через ручку
        :param file_id:
        :param mark_as_viewed:
        :return:
        """
        logger.debug("Getting sticker by id=%s", file_id)
        q_update_shown_at = (
            sa.update(GeneratedImage)
            .values(shown_at=sa.func.now())
            .where(GeneratedImage.file_id == file_id)
            .returning(GeneratedImage)
        )
        try:
            file = await self._s3.get_object(f"{FileStorageDir.AI_GENERATED_STICKER}/{file_id}.png")
            logger.debug("File with sticker id=%s was found", file_id)
        except FileNotExistError:
            file = None
        if mark_as_viewed:
            async with self._db_session_factory() as session:
                (await session.execute(q_update_shown_at)).scalar_one_or_none()
                await session.commit()
            logger.debug("Updated sticker in database as shown")
        return file
