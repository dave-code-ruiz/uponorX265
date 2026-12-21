import pytest
import pytest_socket

# Both pytest-homeassistant and pytest-homeassistant-custom-component load
# themselves through a pytest11 entry point, so no pytest_plugins line is needed.
#
# Both also call pytest_socket.disable_socket() unconditionally before every test.
# On Windows, asyncio's event loop needs a real socketpair for its internal
# self-pipe, so blocking all sockets breaks fixture setup before any test code
# runs. We don't make real network calls in these tests (the JNAP client is
# always mocked), so disable that safety net rather than fight the event loop
# over it.
pytest_socket.disable_socket = lambda *args, **kwargs: None


# pytest-homeassistant's `hass` fixture enables custom integrations on its own.
# pytest-homeassistant-custom-component's does not, and the HA 2026.8 CI leg
# still runs on it. Drop this fixture when that leg goes.
@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield
