import aioboto3
from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from dependency_injector import containers, providers

from config import settings
from database.database import AsyncSessionLocal
from services.achievements import AchievementsService
from services.ai import OpenAIClient
from services.bans import BanService
from services.cache import Cache
from services.clips_ledger import ClipsLedgerService
from services.clips_poller import ClipsPollerService
from services.eventsub_service import TwitchEventSubService
from services.image_resizer import ImageResizer
from services.memes import MemealertsService
from services.memes_v2 import MemealertsOAuthService, MemealertsV2Service
from services.moderation import ModerationService
from services.mqtt import MQTTClient
from services.pants import PantsService
from services.redis_state_manager import RedisStateManager, init_redis
from services.riot import RiotService
from services.riot_integration import RiotIntegrationService
from services.riot_oauth import RiotLoginService
from services.riot_static import RiotStaticDataService
from services.s3 import FileStorage
from services.server_metrics import ServerMetricsService
from services.slovotron import SlovotronService
from services.sse_manager import SSEManager
from services.statistics import StatisticsService
from services.steam import SteamService
from services.stickers import StickersService
from services.stickers_processor import StickerProcessor
from services.stream_category import StreamCategoryService
from services.stream_notifications import StreamNotificationsService
from services.telegram_oidc import TelegramLoginService
from services.tts import TTSService
from services.twitch_token_service import TwitchTokenService
from services.twitchtracker import TwitchTrackerRankService
from services.user_activity import UserActivityService
from twitch.chat.bot import ChatBot, ChatServices
from twitch.client.twitch import Twitch


class Container(containers.DeclarativeContainer):
    wiring_config = containers.WiringConfiguration(
        modules=[
            "routers.api.admin_api",
            "routers.api.bans",
            "routers.api.extension",
            "routers.api.galleries",
            "routers.api.pants",
            "routers.api.twitch_eventsub",
            "routers.api.user_api",
            "routers.api.user.achievements",
            "routers.api.user.memealerts",
            "routers.api.user.likes",
            "routers.api.user.overlay",
            "routers.api.user.eventsub",
            "routers.api.user.rewards",
            "routers.api.user.search",
            "routers.api.user.balance",
            "routers.api.user.streamers",
            "routers.api.user.stats",
            "routers.api.user.staff",
            "routers.api.user.steam",
            "routers.api.user.telegram",
            "routers.api.user.checks",
            "routers.api.user.riot",
            "routers.api.slovotron_webhook",
            "routers.web.service_routes",
            "routers.web.memealerts_routes",
            "routers.web.riot_routes",
            "routers.web.steam_routes",
            "routers.web.telegram_routes",
            "routers.web.pages",
            "routers.web.galleries",
            "routers.web.overlays",
            "routers.web.file_storage",
            "routers.security_helpers",
            "routers.sse",
        ]
    )

    db_session_factory = providers.Object(AsyncSessionLocal)
    redis = providers.Singleton(
        init_redis,
        redis_url=settings.redis.url,
    )
    state_manager = providers.Singleton(
        RedisStateManager,
        redis=redis,
        default_ttl=24 * 60 * 60,
    )
    cache = providers.Singleton(
        Cache,
        redis=redis,
    )
    # Ранг twitchtracker для профиля: кэш + фоновое обновление, рендер не ждёт.
    twitchtracker = providers.Singleton(
        TwitchTrackerRankService,
        cache=cache,
    )
    bans = providers.Singleton(
        BanService,
        db_session_factory=db_session_factory,
        cache=cache,
    )
    # Отметка interacted_at (фоновая, с троттлингом) — зависимость авторизации.
    user_interactions = providers.Singleton(
        UserActivityService,
        db_session_factory=db_session_factory,
    )
    statistics = providers.Singleton(
        StatisticsService,
        db_session_factory=db_session_factory,
        redis=redis,
    )
    achievements = providers.Singleton(
        AchievementsService,
        db_session_factory=db_session_factory,
    )
    pants = providers.Singleton(
        PantsService,
        db_session_factory=db_session_factory,
    )
    server_metrics = providers.Singleton(
        ServerMetricsService,
        db_session_factory=db_session_factory,
        redis=redis,
    )
    twitch = providers.Singleton(Twitch, redis=redis)
    mqtt = providers.Singleton(MQTTClient)
    sse_manager = providers.Singleton(SSEManager, statistics=statistics, redis=redis)
    ai = providers.Singleton(OpenAIClient, db_session_factory=db_session_factory, statistics=statistics)
    memealerts = providers.Singleton(MemealertsService, db_session_factory=db_session_factory)  # deprecated!!!
    memealerts_auth = providers.Singleton(
        MemealertsOAuthService,
        db_session_factory=db_session_factory,
        redis=redis,
        statistics=statistics,
    )
    memealerts_v2 = providers.Singleton(MemealertsV2Service, db_session_factory=db_session_factory)
    twitch_token_service = providers.Singleton(
        TwitchTokenService,
        db_session_factory=db_session_factory,
        redis=redis,
    )
    clips_ledger = providers.Singleton(ClipsLedgerService, db_session_factory=db_session_factory)
    clips_poller = providers.Singleton(
        ClipsPollerService,
        db_session_factory=db_session_factory,
        twitch_token_service=twitch_token_service,
        mqtt=mqtt,
        ledger=clips_ledger,
    )
    stickers_processor = providers.Singleton(StickerProcessor)

    boto_session = providers.Singleton(aioboto3.Session)
    s3 = providers.Singleton(
        FileStorage,
        session=boto_session,
    )

    image_resizer = providers.Factory(ImageResizer)
    stickers_service = providers.Factory(
        StickersService,
        ai=ai,
        img_resizer=image_resizer,
        db_session_factory=db_session_factory,
        s3=s3,
        sticker_processor=stickers_processor,
        statistics=statistics,
    )
    moderation_service = providers.Singleton(ModerationService)
    tts_service = providers.Singleton(
        TTSService,
        db_session_factory=db_session_factory,
        statistics=statistics,
    )
    steam_service = providers.Singleton(SteamService)
    riot = providers.Singleton(
        RiotService,
        cache=cache,
    )
    riot_static = providers.Singleton(
        RiotStaticDataService,
        cache=cache,
    )
    riot_integration = providers.Singleton(
        RiotIntegrationService,
        db_session_factory=db_session_factory,
        riot=riot,
        static=riot_static,
    )
    riot_login_service = providers.Singleton(RiotLoginService)
    stream_category = providers.Singleton(
        StreamCategoryService,
        twitch=twitch,
        steam_service=steam_service,
        cache=cache,
        state_manager=state_manager,
        riot_integration=riot_integration,
    )
    # Сервисы команд и хендлеров чата (сам ChatBot их не использует).
    chat_services = providers.Singleton(
        ChatServices,
        pants=pants,
        achievements=achievements,
        riot_integration=riot_integration,
        stream_category=stream_category,
        moderation=moderation_service,
    )
    chat_bot = providers.Singleton(
        ChatBot,
        db_session_factory=db_session_factory,
        state_manager=state_manager,
        mqtt=mqtt,
        statistics=statistics,
        sse_manager=sse_manager,
        bans=bans,
        services=chat_services,
    )
    slovotron = providers.Singleton(
        SlovotronService, db_session_factory=db_session_factory, chat_bot=chat_bot, ssem=sse_manager
    )
    telegram_login_service = providers.Singleton(TelegramLoginService)
    twitch_eventsub_service = providers.Singleton(
        TwitchEventSubService,
        twitch=twitch,
        chatbot=chat_bot,
        ssem=sse_manager,
        db_session_factory=db_session_factory,
        stickers=stickers_service,
        memealerts=memealerts,
        memealerts_v2=memealerts_v2,
        memealerts_auth=memealerts_auth,
        moderation=moderation_service,
        tts_service=tts_service,
        mqtt=mqtt,
        statistics=statistics,
        cache=cache,
        bans=bans,
    )
    stream_notifications = providers.Singleton(
        StreamNotificationsService,
        twitch=twitch,
        db_session_factory=db_session_factory,
        mqtt=mqtt,
        cache=cache,
    )

    job_store_factory = providers.Factory(
        SQLAlchemyJobStore,
        url=settings.db.url,
    )

    scheduler = providers.Singleton(
        AsyncIOScheduler,
        job_stores=providers.Dict(
            default=job_store_factory,
        ),
        timezone="UTC",
    )
