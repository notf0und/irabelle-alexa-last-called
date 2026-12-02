"""Coordinator for the Alexa Last Called sensor.

Uses Amazon's HTTP/2 push channel for near-instant vocal history updates
(the EqualizerStateChange push triggers a vocal history re-fetch inside
aioamazondevices) plus a lightweight periodic sync that refreshes the
session and catches any missed events. The device list is fetched once at
setup (and lazily on demand) - no heavy device/media polling.
"""

import asyncio
import time
from datetime import timedelta
from pathlib import Path
from typing import override

from aioamazondevices.api import AmazonEchoApi
from aioamazondevices.exceptions import (
    CannotAuthenticate,
    CannotConnect,
    CannotRetrieveData,
)
from aioamazondevices.structures import (
    AmazonDevice,
    AmazonSaveDataConfig,
    AmazonVocalRecord,
)
from aiohttp import ClientSession

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import CONF_LOGIN_DATA, DOMAIN, LOGGER

SCAN_INTERVAL = 300

# aioamazondevices sleeps a fixed 2s before every history fetch to give
# Amazon's backend time to publish the record. We drop that sleep and instead
# poll quickly until a newer record shows up.
FAST_POLL_DELAYS = (0.0, 0.4, 0.6, 0.8, 1.0, 1.2, 1.5)
# Minimum gap between device-list refreshes (Amazon rate-limits this call).
DEVICE_SYNC_COOLDOWN = 300

type AmazonLastCalledConfigEntry = ConfigEntry[AmazonLastCalledCoordinator]


class AmazonLastCalledCoordinator(DataUpdateCoordinator[dict[str, AmazonVocalRecord]]):
    """Coordinator for the Alexa Last Called sensor."""

    config_entry: AmazonLastCalledConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: AmazonLastCalledConfigEntry,
        session: ClientSession,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            LOGGER,
            name=entry.title,
            config_entry=entry,
            update_interval=timedelta(seconds=SCAN_INTERVAL),
        )
        self.api = AmazonEchoApi(
            session,
            entry.data[CONF_USERNAME],
            entry.data[CONF_PASSWORD],
            save_data=AmazonSaveDataConfig(path=Path(hass.config.path(DOMAIN))),
            login_data=entry.data[CONF_LOGIN_DATA],
        )
        self._devices: dict[str, AmazonDevice] = {}
        self._last_device_sync = 0.0
        self._device_sync_task: asyncio.Task | None = None
        self._install_fast_history()
        self.api.on_history_event.append(self.history_state_event_handler)
        self.api.on_history_event.freeze()

    @override
    async def _async_update_data(self) -> dict[str, AmazonVocalRecord]:
        """Lightweight sync: refresh the session and vocal history."""
        try:
            await self.api.login.login_mode_stored_data()
            fetched = await self.api.sync_history_state()
            return {**(self.data or {}), **fetched}
        except CannotConnect as err:
            raise UpdateFailed(f"Unable to connect to Amazon: {err}") from err
        except CannotRetrieveData as err:
            raise UpdateFailed(f"Unable to retrieve data from Amazon: {err}") from err
        except CannotAuthenticate as err:
            raise ConfigEntryAuthFailed(
                f"Invalid authentication with Amazon: {err}"
            ) from err
        except ValueError as err:
            raise UpdateFailed(f"Unable to retrieve data from Amazon: {err}") from err

    def _install_fast_history(self) -> None:
        """Replace the library's fixed 2s wait with short polling."""
        handler = getattr(self.api, "_history_handler", None)
        original = getattr(handler, "get_vocal_history", None)
        if handler is None or original is None:
            return
        try:
            from aioamazondevices.implementation import history

            history.BACKEND_REFRESH_WAIT_SECONDS = 0
        except (ImportError, AttributeError):
            return

        async def fast_get_vocal_history() -> dict[str, AmazonVocalRecord]:
            latest = self.latest_vocal_record
            baseline = latest[1].timestamp if latest else 0
            records: dict[str, AmazonVocalRecord] = {}
            for delay in FAST_POLL_DELAYS:
                if delay:
                    await asyncio.sleep(delay)
                records = await original()
                if any(r.timestamp > baseline for r in records.values()):
                    break
            return records

        handler.get_vocal_history = fast_get_vocal_history

    async def async_sync_devices(self) -> None:
        """Fetch the device list (best-effort, rate-limited)."""
        self._last_device_sync = time.monotonic()
        try:
            self._devices = await self.api.get_devices_data()
        except Exception as err:  # noqa: BLE001 - never block setup
            LOGGER.warning("Device list fetch failed (names may be missing): %s", err)

    async def history_state_event_handler(
        self, vocal_records: dict[str, AmazonVocalRecord]
    ) -> None:
        """Handle pushed vocal record events (near-instant)."""
        # Publish first: the sensor must never wait on the device list.
        self.data = {**(self.data or {}), **vocal_records}
        self.async_update_listeners()

        unknown = any(s not in self._devices for s in vocal_records)
        cooled_down = (
            time.monotonic() - self._last_device_sync >= DEVICE_SYNC_COOLDOWN
        )
        if unknown and cooled_down and not (
            self._device_sync_task and not self._device_sync_task.done()
        ):
            # Refresh names in the background, then re-publish.
            self._device_sync_task = self.hass.async_create_task(
                self._async_background_device_sync()
            )

    async def _async_background_device_sync(self) -> None:
        await self.async_sync_devices()
        self.async_update_listeners()

    @property
    def devices(self) -> dict[str, AmazonDevice]:
        """Devices (serial -> device)."""
        return self._devices

    @property
    def latest_vocal_record(self) -> tuple[str, AmazonVocalRecord] | None:
        """Return the (serial, record) pair with the most recent timestamp."""
        best: tuple[str, AmazonVocalRecord] | None = None
        for serial, record in (self.data or {}).items():
            if best is None or record.timestamp > best[1].timestamp:
                best = (serial, record)
        return best
