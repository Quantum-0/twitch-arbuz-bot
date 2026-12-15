# ruff: noqa: S101

"""Юнит-тесты utils/observability: троттлер error-логов и trace_id-фильтр."""

import logging

from opentelemetry.sdk.trace import TracerProvider

from utils.observability import OTelTraceFilter, error_throttled, should_log


class TestShouldLog:
    def test_first_call_allowed(self):
        assert should_log("test:first", period=3600) is True

    def test_repeated_within_period_suppressed(self):
        assert should_log("test:second", period=3600) is True
        assert should_log("test:second", period=3600) is False
        assert should_log("test:second", period=3600) is False

    def test_different_keys_independent(self):
        assert should_log("test:third", period=3600) is True
        assert should_log("test:third-b", period=3600) is True

    def test_allowed_again_after_period(self, monkeypatch):
        import utils.observability as obs

        key = "test:fourth"
        assert should_log(key, period=10) is True
        # прошло 15с «монотонного» времени — снова можно
        real_monotonic = obs.time.monotonic
        monkeypatch.setattr(obs.time, "monotonic", lambda: real_monotonic() + 15)
        assert should_log(key, period=10) is True


class TestErrorThrottled:
    def test_error_then_debug(self, caplog):
        logger = logging.getLogger("test.throttled")
        with caplog.at_level(logging.DEBUG, logger="test.throttled"):
            try:
                raise ValueError("boom")
            except ValueError:
                error_throttled(logger, "test:caplog", "Boom %s", "arg")
                error_throttled(logger, "test:caplog", "Boom %s", "arg")

        assert [r.levelname for r in caplog.records] == ["ERROR", "DEBUG"]
        assert caplog.records[0].getMessage() == "Boom arg"
        assert caplog.records[0].exc_info[1].args == ("boom",)
        assert caplog.records[1].exc_info[1].args == ("boom",)


class TestOTelTraceFilter:
    def test_no_span_writes_dash(self):
        record = logging.LogRecord("test", logging.INFO, "path", 1, "msg", None, None)
        assert OTelTraceFilter().filter(record) is True
        assert record.trace_id == "-"

    def test_active_span_writes_hex_id(self):
        # локальный провайдер без процессоров: span нигде не экспортируется,
        # но живёт в контексте — этого достаточно для фильтра
        tracer = TracerProvider().get_tracer(__name__)
        with tracer.start_as_current_span("test-span") as span:
            record = logging.LogRecord("test", logging.INFO, "path", 1, "msg", None, None)
            OTelTraceFilter().filter(record)
            ctx = span.get_span_context()
            assert record.trace_id == f"{ctx.trace_id:032x}"
        # после выхода из span — снова прочерк
        record = logging.LogRecord("test", logging.INFO, "path", 1, "msg", None, None)
        OTelTraceFilter().filter(record)
        assert record.trace_id == "-"
