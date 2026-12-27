"""Config and options flows for the Power NI Keypad+ BLE integration."""

from __future__ import annotations

import asyncio
import re
from typing import Any

import probatio as vol
from homeassistant.components.bluetooth import (
    BluetoothServiceInfoBleak,
    async_discovered_service_info,
    async_scanner_devices_by_address,
)
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_ADDRESS, CONF_NAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import format_mac

from .const import (
    CONF_AUTO_SYNC_HISTORY,
    CONF_PROXY_SOURCE,
    CONF_RESTART_PROXY,
    CONF_SCAN_INTERVAL,
    DEFAULT_AUTO_SYNC_HISTORY,
    DEFAULT_RESTART_PROXY,
    DEFAULT_SCAN_INTERVAL_MINUTES,
    DOMAIN,
    MAX_SCAN_INTERVAL_MINUTES,
    METER_NAME_REGEX,
    MIN_SCAN_INTERVAL_MINUTES,
    REPOSITORY_URL,
    SERVICE_UUID,
)
from .pairing import PairingError, PairingSession, pairing_action
from .proxy import (
    canonical_source,
    esphome_entry_for_source,
    proxy_name,
)

_MANUAL_CHOICE = "__manual__"
_MAC_RE = re.compile(r"^([0-9a-f]{2}:){5}[0-9a-f]{2}$")


def _is_powerni_meter(info: BluetoothServiceInfoBleak) -> bool:
    """Return True if advertisement matches Power NI Freedom Unit name or service UUID."""
    name = (info.name or "").strip()
    if METER_NAME_REGEX.match(name):
        return True
    target = SERVICE_UUID.lower()
    return any(uuid.lower() == target for uuid in info.service_uuids)


def _reset_code_for_name(name: str) -> str:
    """Return the Freedom Unit keypad Bluetooth reset code for a meter serial."""
    upper = name.strip().upper()
    if upper.startswith("B") and len(upper) == 8 and upper[1:].isdigit():
        return "*159268#"
    if upper.startswith("PNI") and len(upper) == 8 and upper[3:].isdigit():
        return "*0#"
    return "*159268# (B#######) or *0# (PNI#####)"


def _format_visible_scanners(hass: HomeAssistant, address: str) -> str:
    """Return a concise summary of connectable proxies/adapters currently seeing `address`."""
    scanners = list(
        async_scanner_devices_by_address(hass, address, connectable=True)
    )
    if not scanners:
        return "None currently visible"
    scanners.sort(
        key=lambda sd: (
            sd.advertisement.rssi if sd.advertisement.rssi is not None else -999
        ),
        reverse=True,
    )
    parts: list[str] = []
    for sd in scanners[:3]:
        rssi = (
            f"{sd.advertisement.rssi} dBm"
            if sd.advertisement.rssi is not None
            else "n/a"
        )
        parts.append(f"{sd.scanner.name} ({rssi})")
    return ", ".join(parts)


class PowerNIConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Power NI Keypad+ BLE."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._discovery_info: BluetoothServiceInfoBleak | None = None
        self._discovered_devices: dict[str, str] = {}

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> PowerNIOptionsFlow:
        """Return the options flow."""
        return PowerNIOptionsFlow()

    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> ConfigFlowResult:
        """Handle Bluetooth auto-discovery."""
        if not _is_powerni_meter(discovery_info):
            return self.async_abort(reason="not_supported")

        address = discovery_info.address.upper()
        await self.async_set_unique_id(address)
        self._abort_if_unique_id_configured()

        self._discovery_info = discovery_info
        name = discovery_info.name or f"Power NI {address}"
        self.context["title_placeholders"] = {"name": name}
        return await self.async_step_bluetooth_confirm()

    async def async_step_bluetooth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm Bluetooth discovery."""
        assert self._discovery_info is not None
        address = self._discovery_info.address.upper()
        name = self._discovery_info.name or f"Power NI {address}"

        if user_input is not None:
            return self.async_create_entry(
                title=name,
                data={CONF_ADDRESS: address, CONF_NAME: name},
            )

        self._set_confirm_only()
        return self.async_show_form(
            step_id="bluetooth_confirm",
            description_placeholders={
                "name": name,
                "address": address,
                "scanners": _format_visible_scanners(self.hass, address),
                "reset_code": _reset_code_for_name(name),
            },
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle user-initiated setup."""
        if user_input is not None:
            selection = user_input[CONF_ADDRESS]
            if selection == _MANUAL_CHOICE:
                return await self.async_step_manual()
            address = selection.upper()
            await self.async_set_unique_id(address, raise_on_progress=False)
            self._abort_if_unique_id_configured()
            label = self._discovered_devices.get(address, f"Power NI {address}")
            name = label.split(" (")[0]
            return self.async_create_entry(
                title=name,
                data={CONF_ADDRESS: address, CONF_NAME: name},
            )

        current_ids = self._async_current_ids()
        self._discovered_devices = {}
        for info in async_discovered_service_info(self.hass, connectable=True):
            address = info.address.upper()
            if (
                address in current_ids
                or address in self._discovered_devices
                or not _is_powerni_meter(info)
            ):
                continue
            name = info.name or "Power NI Meter"
            self._discovered_devices[address] = f"{name} ({address})"

        if not self._discovered_devices:
            return await self.async_step_manual()

        choices = {
            **self._discovered_devices,
            _MANUAL_CHOICE: "Enter MAC address manually",
        }
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({vol.Required(CONF_ADDRESS): vol.In(choices)}),
        )

    async def async_step_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle manual Bluetooth MAC entry."""
        errors: dict[str, str] = {}
        if user_input is not None:
            raw_mac = user_input[CONF_ADDRESS].strip()
            formatted = format_mac(raw_mac)
            if not _MAC_RE.match(formatted):
                errors[CONF_ADDRESS] = "invalid_mac"
            else:
                address = formatted.upper()
                name = (user_input.get(CONF_NAME) or f"Power NI {address}").strip()
                await self.async_set_unique_id(address, raise_on_progress=False)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=name,
                    data={CONF_ADDRESS: address, CONF_NAME: name},
                )

        return self.async_show_form(
            step_id="manual",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_ADDRESS): str,
                    vol.Optional(CONF_NAME, default="Power NI Meter"): str,
                }
            ),
            errors=errors,
        )


class PowerNIOptionsFlow(OptionsFlow):
    """Handle options flow for Power NI Keypad+ BLE."""

    _pair_source: str = ""
    _pair_session: PairingSession | None = None
    _pair_task: asyncio.Task[None] | None = None
    _pin_task: asyncio.Task[bool] | None = None
    _pair_result: str = "pair_success"

    def _paired_labels(self, coordinator: Any) -> str:
        """Name the proxies that have read this meter, so can act as fallbacks."""
        main = getattr(coordinator, "primary_source", None)
        names = [
            f"{proxy_name(self.hass, source)} ({'main' if source == main else 'fallback'})"
            for source in getattr(coordinator, "_paired_sources", [])
        ]
        return ", ".join(names) or "-"

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose between changing settings and pairing another proxy."""
        return self.async_show_menu(step_id="init", menu_options=["settings", "pair_proxy"])

    async def async_step_pair_proxy(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose which proxy to pair with the meter."""
        coordinator = getattr(self.config_entry, "runtime_data", None)
        if coordinator is None:
            return self.async_abort(reason="not_loaded")
        if user_input is not None:
            self._pair_source = user_input[CONF_PROXY_SOURCE]
            if pairing_action(self.hass, self._pair_source) is None:
                return self.async_abort(
                    reason="pair_unsupported",
                    description_placeholders={"repo_url": REPOSITORY_URL},
                )
            self._pair_session = PairingSession(coordinator, self._pair_source)
            return await self.async_step_pair_ready()

        choices: dict[str, str] = {}
        scanners = async_scanner_devices_by_address(
            self.hass, coordinator.address, connectable=True
        )
        for sd in sorted(scanners, key=lambda sd: sd.advertisement.rssi, reverse=True):
            source = canonical_source(self.hass, sd.scanner.source)
            # Local adapters pair through the operating system instead.
            if (
                source in coordinator._paired_sources
                or esphome_entry_for_source(self.hass, source) is None
            ):
                continue
            name = proxy_name(self.hass, source, sd.scanner.name)
            label = f"{name} ({sd.advertisement.rssi} dBm)"
            if pairing_action(self.hass, source) is None:
                label += " - needs pairing add-on"
            choices[source] = label
        if not choices:
            return self.async_abort(reason="no_proxies")
        return self.async_show_form(
            step_id="pair_proxy",
            data_schema=vol.Schema({vol.Required(CONF_PROXY_SOURCE): vol.In(choices)}),
            description_placeholders={"paired": self._paired_labels(coordinator)},
        )

    async def async_step_pair_ready(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the PIN before starting, as the keypad only waits 30 seconds."""
        assert self._pair_session is not None
        if user_input is not None:
            return await self.async_step_pair_progress()
        return self.async_show_form(
            step_id="pair_ready",
            data_schema=vol.Schema({}),
            description_placeholders={"pin": self._pair_session.pin},
        )

    async def async_step_pair_progress(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show progress while the proxy connects, waits for the PIN, and is tested."""
        assert self._pair_session is not None
        if self._pair_task is None or self._pin_task is None:
            pin_wanted = asyncio.Event()
            self._pair_task = self.hass.async_create_task(
                self._pair_session.async_run(pin_wanted)
            )
            self._pin_task = self.hass.async_create_task(pin_wanted.wait())
            pin_task = self._pin_task
            self._pair_task.add_done_callback(lambda _task: pin_task.cancel())

        if not self._pair_task.done():
            waiting = not self._pin_task.done()
            return self.async_show_progress(
                step_id="pair_progress",
                progress_action="connecting" if waiting else "enter_pin",
                description_placeholders={"pin": self._pair_session.pin},
                progress_task=self._pin_task if waiting else self._pair_task,
            )
        try:
            await self._pair_task
        except PairingError as err:
            self._pair_result = err.reason
        return self.async_show_progress_done(next_step_id="pair_done")

    async def async_step_pair_done(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Report the outcome."""
        return self.async_abort(
            reason=self._pair_result,
            description_placeholders={
                "proxy": proxy_name(self.hass, self._pair_source),
                "repo_url": REPOSITORY_URL,
            },
        )

    @callback
    def async_remove(self) -> None:
        """Stop pairing if the dialog is closed."""
        if self._pair_task is not None:
            self._pair_task.cancel()

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage poll interval and optional proxy pinning."""
        if user_input is not None:
            return self.async_create_entry(
                title="",
                data={
                    **self.config_entry.options,
                    CONF_SCAN_INTERVAL: int(user_input[CONF_SCAN_INTERVAL]),
                    CONF_PROXY_SOURCE: user_input.get(CONF_PROXY_SOURCE, ""),
                    CONF_AUTO_SYNC_HISTORY: bool(
                        user_input.get(CONF_AUTO_SYNC_HISTORY, DEFAULT_AUTO_SYNC_HISTORY)
                    ),
                    CONF_RESTART_PROXY: bool(
                        user_input.get(CONF_RESTART_PROXY, DEFAULT_RESTART_PROXY)
                    ),
                },
            )

        address = (
            self.config_entry.data.get(CONF_ADDRESS)
            or self.config_entry.unique_id
            or ""
        ).upper()
        current_interval = int(
            self.config_entry.options.get(
                CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL_MINUTES
            )
        )
        current_proxy = self.config_entry.options.get(CONF_PROXY_SOURCE, "")
        current_auto_sync = bool(
            self.config_entry.options.get(
                CONF_AUTO_SYNC_HISTORY, DEFAULT_AUTO_SYNC_HISTORY
            )
        )

        scanners = (
            sorted(
                async_scanner_devices_by_address(self.hass, address, connectable=True),
                key=lambda sd: (
                    sd.advertisement.rssi if sd.advertisement.rssi is not None else -999
                ),
                reverse=True,
            )
            if address
            else []
        )

        coordinator = getattr(self.config_entry, "runtime_data", None)
        preferred_source: str | None = getattr(
            coordinator, "_preferred_proxy_source", None
        )
        auto_label = "Automatic (strongest proxy / adapter)"
        if preferred_source:
            preferred_label = preferred_source
            for sd in scanners:
                if canonical_source(self.hass, sd.scanner.source) == canonical_source(
                    self.hass, preferred_source
                ):
                    preferred_label = proxy_name(
                        self.hass, preferred_source, sd.scanner.name
                    )
                    break
            auto_label = f"Automatic (currently: {preferred_label})"

        scanner_choices: dict[str, str] = {"": auto_label}
        for sd in scanners:
            source = canonical_source(self.hass, sd.scanner.source)
            label = proxy_name(self.hass, source, sd.scanner.name)
            if label != sd.scanner.name or source in label.upper():
                scanner_choices[source] = f"{label} ({sd.advertisement.rssi} dBm)"
            else:
                scanner_choices[source] = (
                    f"{label} ({source}, {sd.advertisement.rssi} dBm)"
                )
        if current_proxy and current_proxy not in scanner_choices:
            scanner_choices[current_proxy] = (
                f"{proxy_name(self.hass, current_proxy)} (not heard now)"
            )

        return self.async_show_form(
            step_id="settings",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_SCAN_INTERVAL, default=current_interval): vol.All(
                        vol.Coerce(int),
                        vol.Range(
                            min=MIN_SCAN_INTERVAL_MINUTES,
                            max=MAX_SCAN_INTERVAL_MINUTES,
                        ),
                    ),
                    vol.Optional(CONF_PROXY_SOURCE, default=current_proxy): vol.In(
                        scanner_choices
                    ),
                    vol.Optional(
                        CONF_AUTO_SYNC_HISTORY, default=current_auto_sync
                    ): bool,
                    vol.Optional(
                        CONF_RESTART_PROXY,
                        default=bool(
                            self.config_entry.options.get(
                                CONF_RESTART_PROXY, DEFAULT_RESTART_PROXY
                            )
                        ),
                    ): bool,
                }
            ),
            description_placeholders={"paired": self._paired_labels(coordinator)},
        )
