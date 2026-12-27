"""Pair an ESPHome Bluetooth proxy with the meter from Home Assistant.

The proxy needs `examples/esphome-pairing.yaml`, because stock ESPHome firmware
cannot take part in the PIN pairing that the meter requires.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from typing import TYPE_CHECKING, Any

from bleak.exc import BleakError
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError

from .client import SECTION_BALANCE, PowerNIProtocolError, async_read_meter
from .proxy import esphome_entry_for_source, visible_scanners

if TYPE_CHECKING:
    from .coordinator import PowerNIDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)

EVENT_PAIRING = "esphome.powerni_pairing"
ACTION_SUFFIX = "powerni_pair"
# Longer than the add-on's own limit, so its verdict arrives first.
CONNECT_TIMEOUT_SECONDS = 125.0
PIN_TIMEOUT_SECONDS = 60.0
RESTART_SETTLE_SECONDS = 10.0
VERIFY_TIMEOUT_SECONDS = 150.0


class PairingError(HomeAssistantError):
    """Pairing failed; `reason` is the config flow abort key."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def pairing_action(hass: HomeAssistant, source: str) -> str | None:
    """Return the proxy's pairing action name if its firmware provides one."""
    entry = esphome_entry_for_source(hass, source)
    name = entry.data.get("device_name") if entry is not None else None
    if not name:
        return None
    action = f"{name.replace('-', '_')}_{ACTION_SUFFIX}"
    return action if hass.services.has_service("esphome", action) else None


class PairingSession:
    """Drive one pairing attempt, holding off meter polls until it ends."""

    def __init__(self, coordinator: PowerNIDataUpdateCoordinator, source: str) -> None:
        self._coordinator = coordinator
        self._hass = coordinator.hass
        self._source = source.upper()
        self._stages: asyncio.Queue[str] = asyncio.Queue()
        self.pin = f"{secrets.randbelow(900_000) + 100_000}"

    async def _next_stage(self, timeout: float) -> str:
        try:
            async with asyncio.timeout(timeout):
                return await self._stages.get()
        except TimeoutError:
            return "timeout"

    async def async_run(self, pin_wanted: asyncio.Event) -> None:
        """Pair and then verify with a real read. Sets `pin_wanted` at PIN entry."""
        action = pairing_action(self._hass, self._source)
        entry = esphome_entry_for_source(self._hass, self._source)
        if action is None or entry is None:
            raise PairingError("pair_unsupported")

        @callback
        def _on_event(event: Event[Any]) -> None:
            self._stages.put_nowait(str(event.data.get("stage")))

        async with self._coordinator._connect_lock:
            unsubscribe = self._hass.bus.async_listen(EVENT_PAIRING, _on_event)
            try:
                try:
                    await self._hass.services.async_call(
                        "esphome",
                        action,
                        {"address": self._coordinator.address, "pin": self.pin},
                        blocking=True,
                    )
                except HomeAssistantError as err:
                    _LOGGER.warning("Could not start pairing: %s", err)
                    raise PairingError("pair_unsupported") from err
                if await self._next_stage(CONNECT_TIMEOUT_SECONDS) != "enter_pin":
                    raise PairingError("pair_not_found")
                pin_wanted.set()
                if await self._next_stage(PIN_TIMEOUT_SECONDS) != "paired":
                    raise PairingError("pair_failed")
            finally:
                unsubscribe()
            await self._async_verify()

    async def _async_verify(self) -> None:
        """Read the balance through the proxy once it has restarted."""
        await asyncio.sleep(RESTART_SETTLE_SECONDS)
        started = time.monotonic()
        while time.monotonic() - started < VERIFY_TIMEOUT_SECONDS:
            await asyncio.sleep(3)
            scanner_dev = visible_scanners(self._hass, self._coordinator.address).get(
                self._source
            )
            if scanner_dev is None:
                continue
            heard = scanner_dev.scanner.discovered_device_timestamps.get(
                self._coordinator.address, 0.0
            )
            if heard < started:
                continue
            client = None
            disconnected = asyncio.Event()
            try:
                client = await self._coordinator._async_connect(
                    scanner_dev.ble_device,
                    self._source,
                    lambda _client, event=disconnected: event.set(),  # type: ignore[misc]
                )
                await async_read_meter(
                    client,
                    _LOGGER,
                    frozenset({SECTION_BALANCE}),
                    disconnected=disconnected,
                    prefer_write_with_response=self._coordinator._write_with_response,
                )
            except (BleakError, PowerNIProtocolError, TimeoutError) as err:
                _LOGGER.warning("Paired, but the test read failed: %s", err)
                raise PairingError("pair_unverified") from err
            finally:
                if client is not None and client.is_connected:
                    await client.disconnect()
            self._coordinator.async_add_paired_source(self._source)
            return
        raise PairingError("pair_unverified")
