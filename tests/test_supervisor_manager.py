"""Tests for Supervisor add-on info/logs (supervisor_manager.py).

Unlike the WS-loopback-backed tools, there's no way to stand up a real
Supervisor in this test environment - hassio's own setup requires
actually running under Home Assistant OS/Supervised. These tests verify
our own logic (the not-available/not-ready guard, which log path is
taken, and the shape built from a client's response) against mocks, not a
real Supervisor round-trip - an actual end-to-end check needs a real
Supervised/HA OS instance.

"hassio loaded" is simulated the way HA's own `is_hassio` checks it:
"hassio" in hass.config.components.
"""

from dataclasses import dataclass
from unittest.mock import AsyncMock, MagicMock

import aiohasupervisor.models
import pytest
from aiohasupervisor import SupervisorError
from homeassistant.components.hassio.handler import HassioAPIError
from homeassistant.core import HomeAssistant

from custom_components.ha_dev_tools.supervisor_manager import (
    _HASSIO_DATA_KEY,
    SupervisorNotAvailableError,
    SupervisorNotReadyError,
    get_addon_logs,
    list_addons,
)

_MODULE = "custom_components.ha_dev_tools.supervisor_manager"


@dataclass
class _FakeLogsOptions:
    """Stand-in for aiohasupervisor 0.11's LogsOptions (absent from 0.6)."""

    lines: int | None = None


class _FakeLineIterator:
    """Stand-in for aiohasupervisor's ResponseLineIterator."""

    def __init__(self, lines: list[str], fail_after: int | None = None) -> None:
        self._lines = lines
        self._fail_after = fail_after
        self._index = 0
        self.closed = False

    def __aiter__(self) -> "_FakeLineIterator":
        return self

    async def __anext__(self) -> str:
        if self._fail_after is not None and self._index == self._fail_after:
            raise SupervisorError("stream broke")
        if self._index >= len(self._lines):
            raise StopAsyncIteration
        self._index += 1
        return self._lines[self._index - 1]

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def no_supervisor_env(monkeypatch):
    """Core-only: the Supervisor sets SUPERVISOR for the Core it runs."""
    monkeypatch.delenv("SUPERVISOR", raising=False)


@pytest.fixture
def hassio_loaded(hass: HomeAssistant, monkeypatch):
    """HA OS/Supervised with hassio set up."""
    monkeypatch.setenv("SUPERVISOR", "172.30.32.2")
    hass.config.components.add("hassio")


@pytest.fixture
def typed_logs(monkeypatch):
    """A supervisor client whose addons client has addon_logs (aiohasupervisor 0.11+)."""
    monkeypatch.setattr(
        aiohasupervisor.models, "LogsOptions", _FakeLogsOptions, raising=False
    )
    client = MagicMock()
    monkeypatch.setattr(f"{_MODULE}.get_supervisor_client", lambda hass: client)
    return client


@pytest.fixture
def passthrough_logs(monkeypatch):
    """A supervisor client without addon_logs (aiohasupervisor 0.6, HA 2026.10/11)."""
    client = MagicMock()
    client.addons = MagicMock(spec=["list"])
    monkeypatch.setattr(f"{_MODULE}.get_supervisor_client", lambda hass: client)
    return client


@pytest.mark.asyncio
async def test_list_addons_raises_when_not_supervised(
    hass: HomeAssistant, no_supervisor_env
):
    """A default test hass has no hassio set up - Core-only, same as most real installs."""
    with pytest.raises(SupervisorNotAvailableError) as exc_info:
        await list_addons(hass)
    assert not isinstance(exc_info.value, SupervisorNotReadyError)
    assert "add-ons only exist" in str(exc_info.value)


@pytest.mark.asyncio
async def test_get_addon_logs_raises_when_not_supervised(
    hass: HomeAssistant, no_supervisor_env
):
    with pytest.raises(SupervisorNotAvailableError) as exc_info:
        await get_addon_logs(hass, "core_mosquitto")
    assert not isinstance(exc_info.value, SupervisorNotReadyError)


@pytest.mark.asyncio
async def test_not_ready_while_hassio_still_starting(hass: HomeAssistant, monkeypatch):
    """Under the Supervisor but hassio not loaded yet: 'try again', not 'not HA OS' (#206)."""
    monkeypatch.setenv("SUPERVISOR", "172.30.32.2")

    with pytest.raises(SupervisorNotReadyError) as exc_info:
        await list_addons(hass)
    assert "try again" in str(exc_info.value).lower()
    assert "add-ons only exist" not in str(exc_info.value)

    with pytest.raises(SupervisorNotReadyError):
        await get_addon_logs(hass, "core_mosquitto")


@pytest.mark.asyncio
async def test_list_addons_works_without_hassio_hass_data(
    hass: HomeAssistant, hassio_loaded, monkeypatch
):
    """#206: from HA 2026.12 on, hass.data['hassio'] stays empty after a restart.

    The add-on tools must go by hassio being loaded, not by that key.
    """
    from aiohasupervisor.models.addons import AddonState

    assert _HASSIO_DATA_KEY not in hass.data

    mock_addon = MagicMock()
    mock_addon.slug = "core_mosquitto"
    mock_addon.name = "Mosquitto broker"
    mock_addon.state = AddonState.STARTED
    mock_addon.version = "6.4.0"
    mock_addon.version_latest = "6.4.0"
    mock_addon.update_available = False

    mock_client = MagicMock()
    mock_client.addons.list = AsyncMock(return_value=[mock_addon])
    monkeypatch.setattr(f"{_MODULE}.get_supervisor_client", lambda hass: mock_client)

    result = await list_addons(hass)

    assert result == [
        {
            "slug": "core_mosquitto",
            "name": "Mosquitto broker",
            "state": "started",
            "version": "6.4.0",
            "version_latest": "6.4.0",
            "update_available": False,
        }
    ]


# --- typed client (aiohasupervisor 0.11+, HA 2026.12+) ---


@pytest.mark.asyncio
async def test_typed_logs_without_hassio_hass_data(
    hass: HomeAssistant, hassio_loaded, typed_logs
):
    """#206: logs come from the typed client - no hass.data['hassio'] needed."""
    assert _HASSIO_DATA_KEY not in hass.data
    iterator = _FakeLineIterator(["line one", "line two", "line three"])
    typed_logs.addons.addon_logs = AsyncMock(return_value=iterator)

    result = await get_addon_logs(hass, "core_mosquitto")

    assert result == {
        "slug": "core_mosquitto",
        "lines": ["line one", "line two", "line three"],
    }
    typed_logs.addons.addon_logs.assert_awaited_once_with(
        "core_mosquitto", _FakeLogsOptions(lines=None)
    )
    assert iterator.closed


@pytest.mark.asyncio
async def test_typed_logs_passes_lines_to_supervisor_and_trims(
    hass: HomeAssistant, hassio_loaded, typed_logs
):
    """The Supervisor returns at least 2 lines, so lines=1 is trimmed here too."""
    typed_logs.addons.addon_logs = AsyncMock(
        return_value=_FakeLineIterator(["older", "newest"])
    )

    result = await get_addon_logs(hass, "core_mosquitto", lines=1)

    assert result["lines"] == ["newest"]
    typed_logs.addons.addon_logs.assert_awaited_once_with(
        "core_mosquitto", _FakeLogsOptions(lines=1)
    )


@pytest.mark.asyncio
async def test_typed_logs_surfaces_supervisor_error(
    hass: HomeAssistant, hassio_loaded, typed_logs
):
    typed_logs.addons.addon_logs = AsyncMock(
        side_effect=SupervisorError("Addon does not exist")
    )

    result = await get_addon_logs(hass, "not_a_real_addon")

    assert result == {"error": "Addon does not exist"}


@pytest.mark.asyncio
async def test_typed_logs_closes_stream_on_mid_read_error(
    hass: HomeAssistant, hassio_loaded, typed_logs
):
    iterator = _FakeLineIterator(["one", "two"], fail_after=1)
    typed_logs.addons.addon_logs = AsyncMock(return_value=iterator)

    result = await get_addon_logs(hass, "core_mosquitto")

    assert result == {"error": "stream broke"}
    assert iterator.closed


@pytest.mark.asyncio
async def test_typed_logs_error_without_message_names_the_error(
    hass: HomeAssistant, hassio_loaded, typed_logs
):
    typed_logs.addons.addon_logs = AsyncMock(side_effect=SupervisorError())

    result = await get_addon_logs(hass, "core_mosquitto")

    assert result == {"error": "SupervisorError"}


# --- passthrough (aiohasupervisor 0.6, HA 2026.10/11) ---


@pytest.mark.asyncio
async def test_passthrough_logs_returns_lines(
    hass: HomeAssistant, hassio_loaded, passthrough_logs
):
    hass.data[_HASSIO_DATA_KEY] = MagicMock()
    hass.data[_HASSIO_DATA_KEY].send_command = AsyncMock(
        return_value="line one\nline two\nline three\n"
    )

    result = await get_addon_logs(hass, "core_mosquitto")

    assert result == {
        "slug": "core_mosquitto",
        "lines": ["line one", "line two", "line three"],
    }
    hass.data[_HASSIO_DATA_KEY].send_command.assert_called_once_with(
        "/addons/core_mosquitto/logs", method="get", return_text=True, params=None
    )


@pytest.mark.asyncio
async def test_passthrough_logs_asks_supervisor_for_lines(
    hass: HomeAssistant, hassio_loaded, passthrough_logs
):
    """Without `lines` the Supervisor returns only its default 100 - so pass it."""
    hass.data[_HASSIO_DATA_KEY] = MagicMock()
    hass.data[_HASSIO_DATA_KEY].send_command = AsyncMock(
        return_value="\n".join(f"line {i}" for i in range(10))
    )

    result = await get_addon_logs(hass, "core_mosquitto", lines=3)

    assert result["lines"] == ["line 7", "line 8", "line 9"]
    hass.data[_HASSIO_DATA_KEY].send_command.assert_called_once_with(
        "/addons/core_mosquitto/logs",
        method="get",
        return_text=True,
        params={"lines": 3},
    )


@pytest.mark.asyncio
async def test_passthrough_logs_surfaces_api_error(
    hass: HomeAssistant, hassio_loaded, passthrough_logs
):
    hass.data[_HASSIO_DATA_KEY] = MagicMock()
    hass.data[_HASSIO_DATA_KEY].send_command = AsyncMock(
        side_effect=HassioAPIError("Addon does not exist")
    )

    result = await get_addon_logs(hass, "not_a_real_addon")

    assert result == {"error": "Addon does not exist"}


@pytest.mark.asyncio
async def test_passthrough_logs_not_ready_without_client(
    hass: HomeAssistant, hassio_loaded, passthrough_logs
):
    with pytest.raises(SupervisorNotReadyError):
        await get_addon_logs(hass, "core_mosquitto")


@pytest.mark.asyncio
async def test_get_addon_logs_rejects_bad_slug(
    hass: HomeAssistant, hassio_loaded, typed_logs
):
    typed_logs.addons.addon_logs = AsyncMock()

    result = await get_addon_logs(hass, "../supervisor")

    assert "isn't an add-on slug" in result["error"]
    typed_logs.addons.addon_logs.assert_not_called()
