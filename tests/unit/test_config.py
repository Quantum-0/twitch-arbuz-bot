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
    for name in ("BASE_URL", "MQTT_HOST", "TTS_API_URL", "TELEGRAM_SERVICE_API_KEY"):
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
