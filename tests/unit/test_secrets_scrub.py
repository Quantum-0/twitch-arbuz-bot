# ruff: noqa: S101

"""Ключ Riot API не должен попадать в GlitchTip: scrub_secrets чистит событие Sentry целиком."""

from utils.misc import scrub_secrets, scrub_sentry_event

KEY = "RGAPI-1234abcd-1111-2222-3333-444455556666"


def test_key_is_scrubbed_in_nested_event():
    event = {
        "exception": {
            "values": [
                {
                    "type": "RuntimeError",
                    "value": f"failed with {KEY}",
                    "stacktrace": {"frames": [{"vars": {"key": KEY, "n": 1}}]},
                }
            ]
        },
        "extra": {"raw_body": f'{{"api_key": "{KEY}"}}', "errors": [{"input": {"api_key": KEY}}]},
        "breadcrumbs": {"values": [{"message": f"POST /api/admin/riot/key {KEY}"}]},
        "tags": {"request": KEY},
    }

    cleaned = scrub_sentry_event(event, None)

    assert KEY not in str(cleaned)
    assert cleaned["exception"]["values"][0]["stacktrace"]["frames"][0]["vars"] == {"key": "RGAPI-[redacted]", "n": 1}
    assert cleaned["extra"]["errors"][0]["input"]["api_key"] == "RGAPI-[redacted]"
    assert event["tags"]["request"] == KEY  # исходник не мутируем


def test_non_secret_values_are_kept():
    event = {"request": {"url": "https://bot.quantum0.ru/api/admin/riot/key"}, "n": 5, "b": None, "t": ("a", KEY)}
    cleaned = scrub_sentry_event(event, None)

    assert cleaned["request"] == {"url": "https://bot.quantum0.ru/api/admin/riot/key"}
    assert cleaned["n"] == 5
    assert cleaned["b"] is None
    assert cleaned["t"] == ("a", "RGAPI-[redacted]")


def test_short_or_foreign_tokens_untouched():
    assert scrub_secrets("RGAPI-short") == "RGAPI-short"
    assert scrub_secrets("api_key=abc") == "api_key=abc"
