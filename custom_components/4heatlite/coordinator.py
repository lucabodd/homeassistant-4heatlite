"""DataUpdateCoordinator for 4HEAT Lite."""

import logging
import time
from datetime import timedelta

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import FourHeatLiteApi
from .const import (
    COMMAND_FAST_SECONDS,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    FAN_POLL_EVERY,
    IDLE_SCAN_INTERVAL,
    IDLE_STATES,
    MAX_STALE_POLLS,
    PROXY_POLL_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)


class FourHeatLiteCoordinator(DataUpdateCoordinator):
    """Fetch sensor data from the 4HEAT Lite module."""

    def __init__(self, hass: HomeAssistant, host: str) -> None:
        self.api = FourHeatLiteApi(host)
        self._failed_polls = 0
        self._fans: dict = {}
        self._fan_polls_left = 0
        self._proxy_mode = False
        self._fast_until = 0.0
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL),
        )

    def set_proxy_mode(self, enabled: bool) -> None:
        """Switch to longer poll interval when proxy provides real-time data."""
        if enabled:
            self._proxy_mode = True
            self.update_interval = timedelta(seconds=PROXY_POLL_INTERVAL)

    def poll_fast(self) -> None:
        """Poll every minute for a while: the stove was just told to start."""
        self._fast_until = time.monotonic() + COMMAND_FAST_SECONDS
        self._pace(None)

    def _pace(self, state: int | None) -> None:
        """Poll every minute with the fire on, every few minutes with it out."""
        if self._proxy_mode:
            return
        idle = state in IDLE_STATES and time.monotonic() >= self._fast_until
        interval = timedelta(
            seconds=IDLE_SCAN_INTERVAL if idle else DEFAULT_SCAN_INTERVAL
        )
        if interval != self.update_interval:
            _LOGGER.debug("Polling every %s (state %s)", interval, state)
            self.update_interval = interval

    def push_data(self, data: dict) -> None:
        """Inject sensor data from proxy store endpoint."""
        if self.data:
            merged = dict(self.data)
            merged.update(data)
        else:
            merged = data
        # a written fan level must survive the polls that skip the fans
        for key in self._fans.keys() & data.keys():
            self._fans[key] = data[key]
        self.async_set_updated_data(merged)

    def apply_echo(self, response: list | None) -> bool:
        """Publish the value a write command's reply carries, right away.

        The module answers a write with the updated register; without this
        the entity showed the old value until the debounced refresh, and a
        second change made meanwhile looked like it bounced back.
        """
        if not response or not isinstance(response, list) or len(response) < 3:
            return False
        # a reply carrying the whole cache holds the old value of the register
        # just written: only a single-record reply is the echo of the write
        if len(response) != 3:
            return False
        data = self.api.decode_echo(response[2:])
        if not data:
            return False
        self.push_data(data)
        return True

    async def _async_update_data(self) -> dict:
        # Config first: the target register gives the temperature unit that
        # decoding the sensor block needs.
        config = await self.hass.async_add_executor_job(self.api.query_config)
        data = await self.hass.async_add_executor_job(self.api.query_sensors)
        if data is None:
            self._failed_polls += 1
            if self.data and self._failed_polls <= MAX_STALE_POLLS:
                _LOGGER.debug(
                    "Poll failed (%d in a row), keeping last data", self._failed_polls
                )
                return self.data
            raise UpdateFailed("Failed to query 4HEAT Lite module")
        self._failed_polls = 0
        if data.get("state") not in IDLE_STATES:
            data.update(await self.hass.async_add_executor_job(self.api.query_auger))
        if config:
            data.update(config)
        if self._fan_polls_left <= 0 or not self._fans:
            self._fans = await self.hass.async_add_executor_job(self.api.query_fans)
            self._fan_polls_left = FAN_POLL_EVERY
        self._fan_polls_left -= 1
        data.update(self._fans)
        fan_setting = await self.hass.async_add_executor_job(self.api.query_fan_setting)
        data.update(fan_setting)
        self._pace(data.get("state"))
        return data
