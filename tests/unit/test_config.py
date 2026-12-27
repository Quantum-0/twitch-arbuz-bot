# ruff: noqa: S101

"""Конфигурация (config.py): продовые адреса и секреты — только из env.

Дефолты в коде — localhost или пустые значения; обязательные настройки без env дают
ошибку старта, а не тихую работу с заглушкой.
"""

import re

import pytest
from pydantic import AnyHttpUrl, SecretStr, ValidationError

from config import (
    AISettings,
    AppSettings,
    BoostySettings,
    DatabaseSettings,
    MemealertsSettings,
    MonitoringSettings,
    MQTTSettings,
    RedisSettings,
    RiotSettings,
    S3Settings,
    Settings,
    SlovotronSettings,
    SteamSettings,
    TelegramSettings,
    TTSSettings,
    TwitchSettings,
)

IPV4_LITERAL = re.compile(r"(?:\d{1,3}\.){3}\d{1,3}")

SETTINGS_CLASSES = (
    TwitchSettings,
    AppSettings,
    DatabaseSettings,
    RedisSettings,
    MQTTSettings,
    S3Settings,
    AISettings,
    MemealertsSettings,
    TelegramSettings,
    TTSSettings,
    SteamSettings,
    RiotSettings,
    SlovotronSettings,
    MonitoringSettings,
    BoostySettings,
)

# Обязательные поля AppSettings, не относящиеся к проверкам, — любыми значениями.
APP_REQUIRED = {
    "admin_api_login": "admin",
    "admin_api_password": SecretStr("pw"),
    "fernet_key": SecretStr("key"),
    "middleware_secret_key": SecretStr("secret"),
}

URL_DEFAULTS = (
    (AppSettings, "otel_endpoint"),
    (S3Settings, "url"),
    (MemealertsSettings, "redirect_url"),
    (SteamSettings, "return_to_url"),
    (RiotSettings, "rso_redirect_url"),
)


def make_app_settings(**overrides) -> AppSettings:
    return AppSettings(_env_file=None, **APP_REQUIRED, **overrides)


def make_telegram_settings(**overrides) -> TelegramSettings:
    return TelegramSettings(_env_file=None, username=SecretStr("user"), password=SecretStr("pass"), **overrides)


@pytest.fixture(autouse=True)
def settings_env_isolated(monkeypatch):
    """Проверяем дефолты и обязательность, а не локальный ``.env``.

    ``_env_file=None`` отключает только файл: после первого запуска миграций фикстурой
    ``migrations`` содержимое ``.env`` уже подгружено в окружение процесса
    (``alembic/env.py``), поэтому переменные убираем явно.
    """
    for name in ("BASE_URL", "MQTT_HOST", "TTS_API_URL", "TELEGRAM_SERVICE_API_KEY", "OPENAI_BASE_URL"):
        monkeypatch.delenv(name, raising=False)


# ── Обязательные настройки ──────────────────────────────────────────────────


def test_base_url_is_required():
    """Публичный адрес сайта — из env (BASE_URL): продовый дефолт в коде не хранится."""
    with pytest.raises(ValidationError, match="base_url"):
        make_app_settings()


def test_base_url_comes_from_environment(monkeypatch):
    monkeypatch.setenv("BASE_URL", "https://example.test")

    assert make_app_settings().base_url == "https://example.test"


@pytest.mark.parametrize("placeholder", ["changeme", "ChangeMe", "  ", ""])
def test_relay_key_placeholder_is_startup_error(placeholder):
    """Заглушка из старого дефолта и пустое значение — ошибка старта, а не тихие 401 от релея."""
    with pytest.raises(ValidationError, match="service_api_key"):
        make_telegram_settings(service_api_key=placeholder)


def test_relay_key_is_required():
    with pytest.raises(ValidationError, match="service_api_key"):
        TelegramSettings(_env_file=None, username=SecretStr("user"), password=SecretStr("pass"))


def test_relay_key_accepts_real_key():
    settings = make_telegram_settings(service_api_key="real-key")

    assert settings.service_api_key.get_secret_value() == "real-key"


# ── Дефолты ─────────────────────────────────────────────────────────────────


def test_external_services_default_to_localhost():
    """Без env приложение никуда не ходит: брокер MQTT и TTS — локальные адреса."""
    assert MQTTSettings(_env_file=None, username=SecretStr("u"), password=SecretStr("p")).host == "localhost"
    assert TTSSettings(_env_file=None).api_url == "http://localhost:8000/v1/audio/speech"


@pytest.mark.parametrize("cls", SETTINGS_CLASSES)
def test_defaults_hold_no_ip_addresses(cls):
    """В дефолтах нет ни одного IP: раньше там лежал продовый адрес TTS-сервиса."""
    for name, field in cls.model_fields.items():
        default = field.get_default(call_default_factory=True)
        text = default.get_secret_value() if isinstance(default, SecretStr) else str(default)

        assert not IPV4_LITERAL.search(text), f"{cls.__name__}.{name}"


@pytest.mark.parametrize(("cls", "field_name"), URL_DEFAULTS)
def test_url_defaults_are_url_objects(cls, field_name):
    """Дефолт того же типа, что значение из env: без подавления типизации и расхождения str/AnyHttpUrl."""
    assert isinstance(cls.model_fields[field_name].get_default(), AnyHttpUrl)


def test_session_cookie_secure_flag_is_off_by_default():
    """Локально по http cookie с Secure не сохранится; на проде включается env-ом."""
    assert make_app_settings(base_url="https://example.test").session_cookie_https_only is False


def test_boosty_subscribe_url_comes_from_environment(monkeypatch):
    """Адрес страницы подписки Boosty — из env (BOOSTY_SUBSCRIBE_URL): в шаблонах хардкода больше нет."""
    assert BoostySettings(_env_file=None).subscribe_url == "https://boosty.to/quantum0"

    monkeypatch.setenv("BOOSTY_SUBSCRIBE_URL", "https://boosty.to/example/subscriptions")

    assert BoostySettings(_env_file=None).subscribe_url == "https://boosty.to/example/subscriptions"


# ── Утечка голых имён из .env (TWI-45) ───────────────────────────────────────

AI_PROVIDER = "https://api.aitunnel.ru/v1/"
SITE = "https://site.example"


def make_ai_settings(tmp_path, dotenv: str) -> AISettings:
    """AISettings из синтетического .env: только записанные имена, локальный файл не читается."""
    env_file = tmp_path / "test.env"
    env_file.write_text(dotenv, encoding="utf-8")
    return AISettings(_env_file=env_file)


def make_root_settings(ai: dict, app: dict) -> Settings:
    """Корневой Settings целиком из переданных значений: ни окружения, ни локального .env."""
    return Settings(
        _env_file=None,
        app=app,
        ai=ai,
        twitch={
            "client_id": "id",
            "client_secret": "s",
            "webhook_secret": "s",
            "LOGIN_REDIRECT_URL": SITE,
            "REWARD_REDEMPTION_WEBHOOK": SITE,
            "BOT_ACCESS_TOKEN": "t",
            "BOT_REFRESH_TOKEN": "t",
            "EXTENSION_SECRET": "s",
        },
        db={"url": "postgresql://db", "sync_url": "postgresql://db"},
        redis={},
        mqtt={"username": "u", "password": "p"},
        s3={"access_key": "k", "secret_key": "k"},
        memealerts={"client_id": "i", "client_secret": "s", "state_secret": "s"},
        telegram={"service_api_key": "real-key"},
        tts={},
        steam={},
        riot={},
        slovotron={"secret": "00000000-0000-0000-0000-000000000000"},
        monitoring={},
        boosty={},
    )


def test_ai_base_url_ignores_bare_base_url_from_dotenv(tmp_path):
    """Голый BASE_URL из .env (адрес сайта) не попадает в AISettings.

    DotEnvSettingsSource подмешивает в класс все имена .env, не совпавшие с
    «префикс + поле», и заполняет ими одноимённое поле: без validation_alias
    провайдером становился адрес сайта, и OpenAI-клиент ходил в собственный FastAPI.
    Значение api_key не проверяем: в окружении тестов может быть ключ из локального .env.
    """
    ai = make_ai_settings(tmp_path, f"BASE_URL={SITE}\nOPENAI_API_KEY=k\n")

    assert ai.base_url == AI_PROVIDER


@pytest.mark.parametrize("source", ["dotenv", "environ"])
def test_ai_base_url_comes_from_openai_base_url(tmp_path, monkeypatch, source):
    """OPENAI_BASE_URL читается и из .env, и из окружения; окружение приоритетнее файла."""
    proxy = "https://proxy.example/v1/"
    dotenv = f"BASE_URL={SITE}\nOPENAI_API_KEY=k\n"
    if source == "environ":
        monkeypatch.setenv("OPENAI_BASE_URL", proxy)
    else:
        dotenv += f"OPENAI_BASE_URL={proxy}\n"

    assert make_ai_settings(tmp_path, dotenv).base_url == proxy


@pytest.mark.parametrize(
    ("ai_base_url", "app_base_url"),
    [
        (SITE, SITE),  # утечка BASE_URL в AISettings — как было на проде
        (f"{SITE}/v1/", SITE),  # тот же origin, другой путь
        (SITE, f"{SITE}/panel/"),  # путь и хвостовой слэш у адреса сайта
    ],
)
def test_own_site_as_ai_base_url_is_startup_error(ai_base_url, app_base_url):
    """Адрес сайта в роли провайдера ИИ — всегда утечка: ошибка старта, а не 404 в чате."""
    with pytest.raises(ValidationError, match="OPENAI_BASE_URL"):
        make_root_settings(
            ai={"api_key": "k", "OPENAI_BASE_URL": ai_base_url}, app=APP_REQUIRED | {"base_url": app_base_url}
        )


@pytest.mark.parametrize("ai_base_url", [AI_PROVIDER, "http://localhost:1234/v1/", "https://api.site.example/v1/"])
def test_other_ai_base_url_is_accepted(ai_base_url):
    """Другой origin — легальная настройка: дефолт, локальный прокси, поддомен сайта."""
    settings = make_root_settings(
        ai={"api_key": "k", "OPENAI_BASE_URL": ai_base_url}, app=APP_REQUIRED | {"base_url": SITE}
    )

    assert settings.ai.base_url == ai_base_url


def test_prefixed_field_never_repeats_a_bare_env_name():
    """Поле класса с префиксом не называется как голое имя env — иначе у него должен быть алиас.

    Голое имя (поле класса без префикса или validation_alias) DotEnvSettingsSource
    подмешивает во все классы сразу и заполняет одноимённое поле вопреки env_prefix
    (TWI-45: BASE_URL → AISettings.base_url). Инвариант ловит столкновение имён
    до продового .env.
    """
    bare = {name for cls in SETTINGS_CLASSES if not cls.model_config.get("env_prefix") for name in cls.model_fields}
    bare.update(
        alias.lower()
        for cls in SETTINGS_CLASSES
        for field in cls.model_fields.values()
        if isinstance(field.validation_alias, str)
        for alias in (field.validation_alias,)
    )

    shadowed = [
        f"{cls.__name__}.{name}"
        for cls in SETTINGS_CLASSES
        if cls.model_config.get("env_prefix")
        for name, field in cls.model_fields.items()
        if name in bare and field.validation_alias is None
    ]

    assert shadowed == []
