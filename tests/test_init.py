"""Tests for the CA4 humidifier setup with the update grace period."""

from collections.abc import Generator
from datetime import timedelta
import logging
import threading
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

from miio import DeviceException
from miio.integrations.humidifier.zhimi.airhumidifier_miot import OperationMode
from miio.miioprotocol import MiIOProtocol
import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.xiaomi_miio import UPDATE_INTERVAL, miio_patch, resilience
from custom_components.xiaomi_miio.const import (
    CONF_FLOW_TYPE,
    DOMAIN,
    MODEL_AIRHUMIDIFIER_CA4,
)
from homeassistant.const import (
    CONF_DEVICE,
    CONF_HOST,
    CONF_MAC,
    CONF_MODEL,
    CONF_SCAN_INTERVAL,
    CONF_TOKEN,
    STATE_ON,
    STATE_UNAVAILABLE,
    Platform,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.util import dt as dt_util

ENTITY_ID = "humidifier.test_ca4"
DISCOVERY_FAILURE = DeviceException("Unable to discover the device ca4.invalid")


@pytest.fixture
def mock_ca4(monkeypatch: pytest.MonkeyPatch) -> Generator[MagicMock]:
    """Mock the CA4 device and limit setup to the humidifier platform."""
    monkeypatch.setattr(resilience, "DISCOVERY_RETRY_DELAY_SEC", 0)
    device = MagicMock()
    device.ip = "ca4.invalid"
    # The integration wraps device.status, so tests drive this mock instead.
    device.status_mock = device.status = MagicMock(
        return_value=SimpleNamespace(
            is_on=True, mode=OperationMode.Auto, target_humidity=50, humidity=40
        )
    )
    with (
        patch(
            "custom_components.xiaomi_miio.get_platforms",
            return_value=[Platform.HUMIDIFIER],
        ),
        patch(
            "custom_components.xiaomi_miio.AirHumidifierMiot", return_value=device
        ) as device_cls,
    ):
        device.device_cls = device_cls
        yield device


async def _setup(
    hass: HomeAssistant, options: dict[str, Any] | None = None
) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="123456",
        title="test_ca4",
        data={
            CONF_FLOW_TYPE: CONF_DEVICE,
            CONF_HOST: "ca4.invalid",
            CONF_TOKEN: "12345678901234567890123456789012",
            CONF_MODEL: MODEL_AIRHUMIDIFIER_CA4,
            CONF_MAC: "ab:cd:ef:gh:ij:kl",
        },
        options=options or {},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_setup_installs_protocol_patch(
    hass: HomeAssistant, mock_ca4: MagicMock
) -> None:
    """Setting up the integration installs the miIO patch."""
    await _setup(hass)

    assert hass.states.get(ENTITY_ID).state == STATE_ON
    assert getattr(MiIOProtocol.send, miio_patch._PATCH_MARKER, False)


async def test_single_discovery_failure_is_invisible(
    hass: HomeAssistant, mock_ca4: MagicMock
) -> None:
    """A discovery failure that succeeds on retry keeps the entity available."""
    await _setup(hass)
    good = mock_ca4.status_mock.return_value
    mock_ca4.status_mock.side_effect = [DISCOVERY_FAILURE, good]

    async_fire_time_changed(hass, dt_util.utcnow() + UPDATE_INTERVAL)
    await hass.async_block_till_done()

    assert mock_ca4.status_mock.call_count == 3
    assert hass.states.get(ENTITY_ID).state == STATE_ON


async def test_unavailable_after_three_failed_cycles(
    hass: HomeAssistant, mock_ca4: MagicMock
) -> None:
    """The entity keeps its state for two failed cycles, then goes unavailable."""
    await _setup(hass)
    mock_ca4.status_mock.side_effect = DISCOVERY_FAILURE
    now = dt_util.utcnow()

    for cycle in (1, 2):
        now += UPDATE_INTERVAL
        async_fire_time_changed(hass, now)
        await hass.async_block_till_done()
        assert hass.states.get(ENTITY_ID).state == STATE_ON, cycle

    now += UPDATE_INTERVAL
    async_fire_time_changed(hass, now)
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE

    mock_ca4.status_mock.side_effect = None
    now += UPDATE_INTERVAL
    async_fire_time_changed(hass, now)
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY_ID).state == STATE_ON


async def test_ca4_uses_lazy_discovery(
    hass: HomeAssistant, mock_ca4: MagicMock
) -> None:
    """The CA4 handshakes once instead of before every command."""
    await _setup(hass)

    assert mock_ca4.device_cls.call_args.kwargs["lazy_discover"] is True


async def test_default_polling_interval(
    hass: HomeAssistant, mock_ca4: MagicMock
) -> None:
    """Without the option the default interval is used."""
    entry = await _setup(hass)

    assert entry.runtime_data.device_coordinator.update_interval == UPDATE_INTERVAL


async def test_options_flow_sets_polling_interval(
    hass: HomeAssistant, mock_ca4: MagicMock
) -> None:
    """The polling interval can be changed in the options and reloads the entry."""
    entry = await _setup(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SCAN_INTERVAL: 90}
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_SCAN_INTERVAL] == 90
    coordinator = entry.runtime_data.device_coordinator
    assert coordinator.update_interval == timedelta(seconds=90)


@pytest.mark.parametrize("value", [5, 601])
async def test_options_flow_rejects_out_of_range_interval(
    hass: HomeAssistant, mock_ca4: MagicMock, value: int
) -> None:
    """Polling intervals outside 15–600 seconds are rejected."""
    entry = await _setup(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    with pytest.raises(InvalidData):
        await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_SCAN_INTERVAL: value}
        )


async def test_fast_recheck_after_failed_poll(
    hass: HomeAssistant, mock_ca4: MagicMock
) -> None:
    """A failed poll switches to the default interval until the device answers."""
    entry = await _setup(hass, {CONF_SCAN_INTERVAL: 120})
    coordinator = entry.runtime_data.device_coordinator
    assert coordinator.update_interval == timedelta(seconds=120)
    good = mock_ca4.status_mock.return_value
    now = dt_util.utcnow()

    mock_ca4.status_mock.side_effect = DISCOVERY_FAILURE
    now += timedelta(seconds=120)
    async_fire_time_changed(hass, now)
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY_ID).state == STATE_ON
    assert coordinator.update_interval == UPDATE_INTERVAL

    # The recheck comes after the default interval, not the configured one.
    calls = mock_ca4.status_mock.call_count
    now += UPDATE_INTERVAL
    async_fire_time_changed(hass, now)
    await hass.async_block_till_done()
    assert mock_ca4.status_mock.call_count > calls

    mock_ca4.status_mock.side_effect = None
    mock_ca4.status_mock.return_value = good
    now += UPDATE_INTERVAL
    async_fire_time_changed(hass, now)
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY_ID).state == STATE_ON
    assert coordinator.update_interval == timedelta(seconds=120)


async def test_setup_logs_no_deprecation_warnings(
    hass: HomeAssistant, mock_ca4: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    """Setup uses no deprecated Home Assistant APIs."""
    await _setup(hass)

    assert "deprecated" not in caplog.text
    assert "DeviceInfo[" not in caplog.text


async def test_outage_logged_once(
    hass: HomeAssistant, mock_ca4: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    """An outage logs one error naming host and cause, and one recovery."""
    await _setup(hass)
    caplog.clear()
    mock_ca4.status_mock.side_effect = DISCOVERY_FAILURE
    now = dt_util.utcnow()

    for _ in range(5):
        now += UPDATE_INTERVAL
        async_fire_time_changed(hass, now)
        await hass.async_block_till_done()
    assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE

    problems = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(problems) == 1
    assert "ca4.invalid: DeviceException: Unable to discover" in problems[0].message

    mock_ca4.status_mock.side_effect = None
    now += UPDATE_INTERVAL
    async_fire_time_changed(hass, now)
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY_ID).state == STATE_ON
    assert "data recovered" in caplog.text


async def test_poll_refused_while_timed_out_request_runs(
    hass: HomeAssistant,
    mock_ca4: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a timeout the next poll is refused until the old request ends."""
    await _setup(hass)
    good = mock_ca4.status_mock.return_value
    release = threading.Event()
    calls: list[str] = []

    def slow_status() -> Any:
        calls.append("status")
        release.wait(5)
        return good

    monkeypatch.setattr("custom_components.xiaomi_miio.POLLING_TIMEOUT_SEC", 0.05)
    mock_ca4.status_mock.side_effect = slow_status
    now = dt_util.utcnow()

    # The first poll times out; its request keeps running in the executor.
    now += UPDATE_INTERVAL
    async_fire_time_changed(hass, now)
    await hass.async_block_till_done()
    # The second poll is refused without calling the device again.
    now += UPDATE_INTERVAL
    async_fire_time_changed(hass, now)
    await hass.async_block_till_done()
    assert calls == ["status"]
    assert hass.states.get(ENTITY_ID).state == STATE_ON

    release.set()
    await hass.async_add_executor_job(lambda: None)
    mock_ca4.status_mock.side_effect = None
    now += UPDATE_INTERVAL
    async_fire_time_changed(hass, now)
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY_ID).state == STATE_ON
    assert entry_coordinator(hass).last_update_success


def entry_coordinator(hass: HomeAssistant) -> Any:
    """Return the coordinator of the only config entry."""
    return hass.config_entries.async_entries(DOMAIN)[0].runtime_data.device_coordinator
