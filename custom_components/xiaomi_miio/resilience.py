"""Tolerate isolated polling failures of Xiaomi Miio devices.

A single failed poll would otherwise mark the entities unavailable until the
next successful poll, one update interval later. The wrapper below retries a
failed device discovery once and keeps the last known state for a few
consecutive failures before the failure is passed on to the coordinator.

Failed polls inside the grace period are only logged at debug level. When
the device does become unavailable, the coordinator logs one error with the
host and the failure type, and one info message when it recovers.

The polling interval can be made longer in the integration options; after a
failed poll the device is checked again at the default interval.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Mapping
from datetime import timedelta
import logging
import threading
from typing import Any

from construct.core import ConstError
from miio import DeviceException
import probatio

from homeassistant.const import CONF_SCAN_INTERVAL
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .coordinator import UPDATE_INTERVAL

_LOGGER = logging.getLogger(__name__)

DISCOVERY_RETRY_DELAY_SEC = 0.25
MAX_CONSECUTIVE_UPDATE_FAILURES = 3

# Device option: handshake before every command instead of only once (lazy
# discovery). The default follows the integration's per-model setting.
CONF_HANDSHAKE_EVERY_COMMAND = "handshake_every_command"

# Polling interval option of device config entries, in seconds.
DEFAULT_SCAN_INTERVAL_SEC = int(UPDATE_INTERVAL.total_seconds())
MIN_SCAN_INTERVAL_SEC = DEFAULT_SCAN_INTERVAL_SEC
MAX_SCAN_INTERVAL_SEC = 600

# Communication failures only, so programming errors are not hidden.
TRANSIENT_UPDATE_EXCEPTIONS = (
    UpdateFailed,
    TimeoutError,
    OSError,
    ConstError,
)


def _is_discovery_failure(error: BaseException) -> bool:
    """Return True if the update failed because the handshake got no reply."""
    cause = error.__cause__ if isinstance(error, UpdateFailed) else error
    return isinstance(cause, DeviceException) and (
        "Unable to discover the device" in str(cause)
    )


def describe_failure(error: BaseException) -> str:
    """Describe a failed poll, including the error type.

    asyncio timeouts and some python-miio errors have an empty message, which
    left the reason out of the log. An empty message is replaced by the cause
    of the error, if there is one.
    """
    if isinstance(error, UpdateFailed) and error.__cause__ is not None:
        error = error.__cause__
    name = type(error).__name__
    message = str(error)
    if message:
        return f"{name}: {message}"
    if isinstance(error, TimeoutError):
        # asyncio.timeout raises TimeoutError from the CancelledError.
        return f"{name}: no reply within the polling timeout"
    if error.__cause__ is not None:
        return f"{name} ({describe_failure(error.__cause__)})"
    return name


class StatusRequestBusyError(DeviceException):
    """The previous status request of the device is still running."""


def _is_busy(error: BaseException) -> bool:
    cause = error.__cause__ if isinstance(error, UpdateFailed) else error
    return isinstance(cause, StatusRequestBusyError)


def _serialize_status(device: Any) -> None:
    """Refuse to start a status request while the previous one still runs.

    The polling timeout only stops waiting for device.status(); the executor
    thread keeps going through python-miio's own retries. Without this guard
    the next poll could use the same, not thread-safe, protocol object at the
    same time.
    """
    status = getattr(device, "status", None)
    if status is None or getattr(status, "_ca4fix_serialized", False) is True:
        return
    lock = threading.Lock()

    def serialized_status(*args: Any, **kwargs: Any) -> Any:
        if not lock.acquire(blocking=False):
            raise StatusRequestBusyError("Previous status request is still running")
        try:
            return status(*args, **kwargs)
        finally:
            lock.release()

    serialized_status._ca4fix_serialized = True  # type: ignore[attr-defined]
    device.status = serialized_status


def with_update_grace(
    update: Callable[[], Coroutine[Any, Any, Any]], device: Any
) -> Callable[[], Coroutine[Any, Any, Any]]:
    """Wrap a coordinator update method with a discovery retry and grace."""
    device_ip = getattr(device, "ip", "unknown")
    _serialize_status(device)
    last_good_state: Any = None
    consecutive_failures = 0
    poll_result_listeners: list[Callable[[bool], None]] = []

    def _notify(success: bool) -> None:
        for listener in poll_result_listeners:
            listener(success)

    async def _fetch_with_discovery_retry() -> Any:
        """Fetch once, with one extra try after a discovery failure."""
        try:
            return await update()
        except UpdateFailed as ex:
            if not _is_discovery_failure(ex):
                raise

            _LOGGER.debug(
                "Temporary Xiaomi Miio discovery failure for %s; "
                "retrying status once in %.2f seconds: %s",
                device_ip,
                DISCOVERY_RETRY_DELAY_SEC,
                ex,
            )

        await asyncio.sleep(DISCOVERY_RETRY_DELAY_SEC)
        return await update()

    async def async_update() -> Any:
        """Fetch state while tolerating isolated communication failures."""
        nonlocal last_good_state, consecutive_failures

        try:
            state = await _fetch_with_discovery_retry()
        except TRANSIENT_UPDATE_EXCEPTIONS as ex:
            if _is_busy(ex) and last_good_state is not None:
                # The timed-out request is already counted as a failure and
                # ends with python-miio's own timeouts; do not count it twice.
                _LOGGER.debug(
                    "Xiaomi Miio status request for %s still running; "
                    "keeping last known state",
                    device_ip,
                )
                return last_good_state
            _notify(False)
            consecutive_failures = min(
                consecutive_failures + 1, MAX_CONSECUTIVE_UPDATE_FAILURES
            )
            reason = describe_failure(ex)

            if (
                last_good_state is not None
                and consecutive_failures < MAX_CONSECUTIVE_UPDATE_FAILURES
            ):
                _LOGGER.debug(
                    "Xiaomi Miio update failure %s/%s for %s; "
                    "keeping last known state: %s",
                    consecutive_failures,
                    MAX_CONSECUTIVE_UPDATE_FAILURES,
                    device_ip,
                    reason,
                )
                return last_good_state

            # The coordinator logs this once when the device becomes
            # unavailable, and logs the recovery.
            _LOGGER.debug(
                "Xiaomi Miio update failure %s/%s for %s: %s",
                consecutive_failures,
                MAX_CONSECUTIVE_UPDATE_FAILURES,
                device_ip,
                reason,
            )
            raise UpdateFailed(f"{device_ip}: {reason}") from ex

        if consecutive_failures:
            _LOGGER.debug(
                "Xiaomi Miio device %s answered again after %s failed update cycle(s)",
                device_ip,
                consecutive_failures,
            )

        consecutive_failures = 0
        last_good_state = state
        _notify(True)
        return state

    async_update.add_poll_result_listener = poll_result_listeners.append  # type: ignore[attr-defined]
    return async_update


def lazy_discover_for_entry(options: Mapping[str, Any], model_default: bool) -> bool:
    """Return whether to use lazy discovery for a device config entry."""
    return not options.get(CONF_HANDSHAKE_EVERY_COMMAND, not model_default)


def device_options_schema(
    options: Mapping[str, Any], lazy_discover_default: bool
) -> dict[Any, Any]:
    """Return the options flow fields of a device config entry."""
    return {
        probatio.Optional(
            CONF_HANDSHAKE_EVERY_COMMAND,
            default=not lazy_discover_for_entry(options, lazy_discover_default),
        ): bool,
        probatio.Optional(
            CONF_SCAN_INTERVAL,
            default=options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL_SEC),
        ): probatio.All(
            probatio.Coerce(int),
            probatio.Range(min=MIN_SCAN_INTERVAL_SEC, max=MAX_SCAN_INTERVAL_SEC),
        ),
    }


def configure_polling(
    coordinator: DataUpdateCoordinator[Any], options: Mapping[str, Any]
) -> None:
    """Poll at the configured interval, but recheck quickly after a failure.

    With a long interval, a failed poll would otherwise leave the last known
    state in place for several minutes before an outage is noticed. After a
    failure the coordinator polls at the default interval until the device
    answers again, so the grace period lasts as long as with default polling.
    """
    scan_interval = timedelta(
        seconds=options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL_SEC)
    )
    coordinator.update_interval = scan_interval
    add_listener = getattr(coordinator.update_method, "add_poll_result_listener", None)
    if add_listener is None or scan_interval <= UPDATE_INTERVAL:
        return

    def _on_poll_result(success: bool) -> None:
        coordinator.update_interval = scan_interval if success else UPDATE_INTERVAL

    add_listener(_on_poll_result)
