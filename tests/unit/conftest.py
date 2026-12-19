import pytest
from pytest_asyncio import is_async_test

from database.models import User

# Регистрация фикстур БД/клиента: без явного импорта модулей pytest их не видит,
# и все роут-тесты падают с "fixture 'client' not found".
from tests.unit.fixtures.client_fixtures import (  # noqa: F401
    auth_side_effects_override,
    client,
    session_override,
    test_user_cookie,
    user_auth_mock,
)
from tests.unit.fixtures.database_fixtures import (  # noqa: F401
    db_session,
    migrations,
    postgres_container,
    test_engine,
    test_user,
)

# !!! ORDER IS IMPORTANT !!!
from tests.unit.fixtures.twitch_message import twitch_message_event_model, twitch_message_event_raw  # noqa
from twitch.state_manager import InMemoryStateManager


@pytest.fixture
def state_manager():
    return InMemoryStateManager()


@pytest.fixture
def send_message_mock():
    class SendMessageMock:
        def __init__(self):
            self._calls = []

        async def __call__(self, chat: User | str, message: str) -> None:
            self._calls.append((chat, message))

        def assert_sent(self, message: str, chat: str = None):
            if chat:
                assert any(call[1] == message and call[0] == chat for call in self._calls), self._calls
            else:
                assert any(call[1] == message for call in self._calls), self._calls

        def assert_not_sent(self, message: str = None, chat: str = None):
            if message is None:
                assert len(self._calls) == 0
                return
            if chat:
                assert not any(call[1] == message and call[0] == chat for call in self._calls), self._calls
            else:
                assert not any(call[1] == message for call in self._calls), self._calls

    return SendMessageMock()


#
#
# @pytest.mark.asyncio
# @pytest.fixture(scope='session')
# async def client(pg_engine: aiopg.sa.Engine) -> AsyncClient:
#     from app.main import app, startup_event
#
#     await startup_event()
#
#     settings_development = settings.DEVELOPMENT
#     settings.DEVELOPMENT = True
#     async with AsyncClient(
#         app=app, base_url='http://test', headers={'Authorization': 'Bearer dummy'}
#     ) as ac:
#         yield ac
#     settings.DEVELOPMENT = settings_development


def pytest_collection_modifyitems(items):
    pytest_asyncio_tests = (item for item in items if is_async_test(item))
    session_scope_marker = pytest.mark.asyncio(loop_scope="session")
    for async_test in pytest_asyncio_tests:
        async_test.add_marker(session_scope_marker, append=False)
