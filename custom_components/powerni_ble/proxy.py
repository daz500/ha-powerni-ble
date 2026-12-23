"""Bluetooth proxy routing, health checks, and restart helpers."""

from __future__ import annotations

import logging
import re
import time
from typing import Any

import bleak_retry_connector
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from habluetooth import BaseHaScanner, BluetoothScannerDevice
from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .const import ADVERTISEMENT_SILENT_SECONDS

_LOGGER = logging.getLogger(__name__)

_CONF_SOURCE_CONFIG_ENTRY_ID = "source_config_entry_id"
_CONF_BLUETOOTH_MAC = "bluetooth_mac_address"
_MAC_SUFFIX = re.compile(r"\s*\((?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}\)$")


def canonical_source(hass: HomeAssistant, source: str) -> str:
    """Return one stable upper-case address for a proxy.

    An ESPHome proxy that starts Bluetooth after Home Assistant connects is
    registered under its Wi-Fi address instead of its Bluetooth address, so the
    same proxy can change address whenever it or Home Assistant restarts.
    """
    key = source.upper()
    for entry in hass.config_entries.async_entries("esphome"):
        bluetooth_mac = str(entry.data.get(_CONF_BLUETOOTH_MAC) or "").upper()
        if bluetooth_mac and key in (bluetooth_mac, (entry.unique_id or "").upper()):
            return bluetooth_mac
    return key


def scanner_for_source(hass: HomeAssistant, source: str) -> BaseHaScanner | None:
    """Return the running scanner for a proxy under either of its addresses."""
    target = canonical_source(hass, source)
    if (scanner := bluetooth.async_scanner_by_source(hass, target)) is not None:
        return scanner
    for entry in hass.config_entries.async_entries("esphome"):
        if str(entry.data.get(_CONF_BLUETOOTH_MAC) or "").upper() == target:
            return bluetooth.async_scanner_by_source(
                hass, (entry.unique_id or "").upper()
            )
    return None


def proxy_name(hass: HomeAssistant, source: str, scanner_name: str = "") -> str:
    """Return the name the user knows a proxy by, else its scanner name or address."""
    target = canonical_source(hass, source)
    for entry in hass.config_entries.async_entries("bluetooth"):
        if canonical_source(hass, entry.unique_id or "") != target:
            continue
        for device in dr.async_entries_for_config_entry(
            dr.async_get(hass), entry.entry_id
        ):
            name = device.name_by_user or _MAC_SUFFIX.sub("", device.name or "")
            if name.strip():
                return name.strip()
    scanner = scanner_for_source(hass, target)
    if scanner is not None:
        scanner_name = scanner.name or scanner_name
    return scanner_name.strip() or target


def visible_scanners(
    hass: HomeAssistant, address: str
) -> dict[str, BluetoothScannerDevice]:
    """Return connectable scanners with a cached advertisement, by upper-case source."""
    return {
        canonical_source(hass, scanner_dev.scanner.source): scanner_dev
        for scanner_dev in bluetooth.async_scanner_devices_by_address(
            hass, address, connectable=True
        )
    }


def heard_recently(scanner_dev: BluetoothScannerDevice, address: str) -> bool:
    """Return True if this scanner heard the meter itself within the silence window.

    Home Assistant keeps a silent device listed for minutes, so being listed
    does not mean the scanner can still hear it.
    """
    timestamps = getattr(scanner_dev.scanner, "discovered_device_timestamps", None)
    last_heard = timestamps.get(address) if isinstance(timestamps, dict) else None
    if last_heard is None:
        # Listed without a timestamp: trust the listing.
        return True
    return time.monotonic() - last_heard <= ADVERTISEMENT_SILENT_SECONDS


def client_class_for_source(
    source: str | None,
) -> type[bleak_retry_connector.BleakClientWithServiceCache]:
    """Return a client class that only connects through `source`.

    Home Assistant's client ignores which scanner a BLEDevice came from and
    routes each connection through the best-scoring one. Only bonded proxies can
    read the meter, so the route has to be restricted. If Home Assistant ever
    renames this hook the override is unused and its default routing applies.
    """
    # Looked up on each call because Home Assistant swaps in its own class.
    base: Any = bleak_retry_connector.BleakClientWithServiceCache
    if not source:
        return base
    target = source.upper()

    class SourcePinnedClient(base):
        """Bleak client restricted to a single scanner."""

        def _async_get_best_available_backend_and_device(self, manager: Any) -> Any:
            address = self._pinned_address
            for scanner_dev in manager.async_scanner_devices_by_address(address, True):
                if scanner_dev.scanner.source.upper() != target:
                    continue
                backend = self._async_get_backend_for_ble_device(
                    manager, scanner_dev.scanner, scanner_dev.ble_device
                )
                if backend is not None:
                    return backend
                raise BleakError(
                    f"Bluetooth proxy {target} has no free connection slot"
                )
            raise BleakError(f"Bluetooth proxy {target} cannot currently see {address}")

        def __init__(self, device: BLEDevice, *args: Any, **kwargs: Any) -> None:
            self._pinned_address = device.address
            super().__init__(device, *args, **kwargs)

    return SourcePinnedClient


def connected_source(client: Any) -> str | None:
    """Return the scanner a connected client really went through, if known."""
    source = getattr(getattr(client, "_connected_scanner", None), "source", None)
    return source if isinstance(source, str) and source else None


def seconds_since_scanner_heard_anything(
    hass: HomeAssistant, source: str
) -> float | None:
    """Return how long a scanner has heard no device at all (None if offline)."""
    scanner = scanner_for_source(hass, source)
    return None if scanner is None else scanner.time_since_last_detection()


def esphome_entry_for_source(hass: HomeAssistant, source: str) -> ConfigEntry | None:
    """Return the config entry of the device that provides a proxy."""
    target = canonical_source(hass, source)
    for entry in hass.config_entries.async_entries("bluetooth"):
        if canonical_source(hass, entry.unique_id or "") == target:
            owner_id = entry.data.get(_CONF_SOURCE_CONFIG_ENTRY_ID)
            return hass.config_entries.async_get_entry(owner_id) if owner_id else None
    return None


def find_restart_button(hass: HomeAssistant, source: str) -> str | None:
    """Return the enabled restart button of the device behind a proxy."""
    owner = esphome_entry_for_source(hass, source)
    if owner is None:
        return None
    for entity in er.async_entries_for_config_entry(er.async_get(hass), owner.entry_id):
        if (
            entity.domain == "button"
            and entity.disabled_by is None
            and (entity.device_class or entity.original_device_class) == "restart"
        ):
            return entity.entity_id
    return None


async def async_press_restart(hass: HomeAssistant, entity_id: str) -> bool:
    """Press a restart button, returning whether Home Assistant accepted it."""
    state = hass.states.get(entity_id)
    if state is None or state.state == STATE_UNAVAILABLE:
        return False
    try:
        await hass.services.async_call(
            "button", "press", {"entity_id": entity_id}, blocking=True
        )
    except HomeAssistantError as err:
        _LOGGER.warning("Could not press %s: %s", entity_id, err)
        return False
    return True
