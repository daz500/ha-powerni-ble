"""Tests for pairing another ESPHome proxy from the options flow."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.powerni_ble import pairing as pairing_mod
from custom_components.powerni_ble.const import CONF_PROXY_SOURCE
from custom_components.powerni_ble.coordinator import PowerNIDataUpdateCoordinator
from tests.helpers import (
    TEST_ADDRESS,
    TEST_NAME,
    TEST_PROXY_SOURCE,
    TEST_PROXY_SOURCE_2,
    make_config_entry,
    make_sample_meter_data,
    make_scanner_device,
)

NEW = TEST_PROXY_SOURCE_2


@pytest.fixture
def env(hass: HomeAssistant):
    """Provide a loaded entry, a new ESPHome proxy, and its scripted replies."""
    owner = MockConfigEntry(domain="esphome", data={"device_name": "kitchen-proxy"})
    owner.add_to_hass(hass)
    MockConfigEntry(
        domain="bluetooth",
        unique_id=NEW,
        data={"source_config_entry_id": owner.entry_id},
    ).add_to_hass(hass)
    entry = make_config_entry(options={"scan_interval": 15})
    entry.add_to_hass(hass)
    coord = PowerNIDataUpdateCoordinator(hass, entry, TEST_ADDRESS, TEST_NAME)
    coord._paired_sources = [TEST_PROXY_SOURCE]
    entry.runtime_data = coord

    sim = SimpleNamespace(
        entry=entry, coord=coord, stages=["enter_pin", "paired"], calls=[], locked=[]
    )

    async def _pair(call: ServiceCall) -> None:
        sim.calls.append(dict(call.data))
        sim.locked.append(coord._connect_lock.locked())
        for stage in sim.stages:
            hass.bus.async_fire(pairing_mod.EVENT_PAIRING, {"stage": stage})

    sim.install_helper = lambda: hass.services.async_register(
        "esphome", "kitchen_proxy_powerni_pair", _pair
    )
    scanners = [
        make_scanner_device(source=TEST_PROXY_SOURCE),
        make_scanner_device(source=NEW, scanner_name="kitchen", rssi=-70),
        make_scanner_device(source="99:99:99:99:99:99", scanner_name="hci0"),
    ]
    for device in scanners:
        device.scanner.discovered_device_timestamps = {TEST_ADDRESS: float("inf")}  # type: ignore[misc]
    client = MagicMock(is_connected=True, disconnect=AsyncMock())
    sim.read = AsyncMock(return_value=make_sample_meter_data())
    sim.connect = AsyncMock(return_value=client)
    sleep = asyncio.sleep
    with (
        patch(
            "custom_components.powerni_ble.config_flow.async_scanner_devices_by_address",
            return_value=scanners,
        ),
        patch.object(
            pairing_mod,
            "visible_scanners",
            return_value={sd.scanner.source: sd for sd in scanners},
        ),
        patch.object(pairing_mod.asyncio, "sleep", lambda _delay: sleep(0)),
        patch.object(pairing_mod, "CONNECT_TIMEOUT_SECONDS", 0.05),
        patch.object(pairing_mod, "PIN_TIMEOUT_SECONDS", 0.05),
        patch.object(pairing_mod, "async_read_meter", sim.read),
        patch.object(coord, "_async_connect", sim.connect),
    ):
        yield sim


async def _choose_proxy(hass: HomeAssistant, sim: Any) -> Any:
    options = hass.config_entries.options
    result = await options.async_init(sim.entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    result = await options.async_configure(
        result["flow_id"], {"next_step_id": "pair_proxy"}
    )
    assert result["step_id"] == "pair_proxy"
    assert result["data_schema"] is not None
    # Neither the paired proxy nor the local adapter is offered.
    assert list(result["data_schema"].schema[CONF_PROXY_SOURCE].container) == [NEW]
    return await options.async_configure(result["flow_id"], {CONF_PROXY_SOURCE: NEW})


async def _pair(hass: HomeAssistant, sim: Any) -> str:
    result = await _choose_proxy(hass, sim)
    assert result["step_id"] == "pair_ready"
    pin = result["description_placeholders"]["pin"]
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    flow_id = result["flow_id"]
    for _ in range(10):
        await hass.async_block_till_done()
        if result["type"] is not FlowResultType.SHOW_PROGRESS:
            break
        result = await hass.config_entries.options.async_configure(flow_id)
    if result["type"] is FlowResultType.SHOW_PROGRESS_DONE:
        result = await hass.config_entries.options.async_configure(flow_id)
    assert result["type"] is FlowResultType.ABORT
    assert sim.calls == [{"address": TEST_ADDRESS, "pin": pin}]
    assert len(pin) == 6 and pin.isdigit()
    # Polls are held off during pairing and allowed again afterwards.
    assert sim.locked == [True]
    assert not sim.coord._connect_lock.locked()
    return str(result["reason"])


async def test_pairing_adds_fallback_after_test_read(
    hass: HomeAssistant, env: Any
) -> None:
    """A successful pairing is checked through that proxy and then remembered."""
    env.install_helper()
    assert await _pair(hass, env) == "pair_success"
    assert env.connect.await_args.args[1] == NEW
    assert env.coord._paired_sources == [TEST_PROXY_SOURCE, NEW]


@pytest.mark.parametrize(
    ("stages", "reason"),
    [
        ([], "pair_not_found"),
        (["failed"], "pair_not_found"),
        (["enter_pin"], "pair_failed"),
        (["enter_pin", "failed"], "pair_failed"),
    ],
)
async def test_pairing_failures_are_explained(
    hass: HomeAssistant, env: Any, stages: list[str], reason: str
) -> None:
    """Each failed stage ends with its own message and adds nothing."""
    env.install_helper()
    env.stages = stages
    assert await _pair(hass, env) == reason
    assert env.coord._paired_sources == [TEST_PROXY_SOURCE]


async def test_unverified_pairing_is_not_added(hass: HomeAssistant, env: Any) -> None:
    """A proxy that cannot complete a read is not trusted as a fallback."""
    env.install_helper()
    env.read.side_effect = TimeoutError
    assert await _pair(hass, env) == "pair_unverified"
    assert env.coord._paired_sources == [TEST_PROXY_SOURCE]


async def test_proxy_without_helper_explains_what_to_install(
    hass: HomeAssistant, env: Any
) -> None:
    """Stock firmware cannot pair, so the dialog gives the YAML to add."""
    result = await _choose_proxy(hass, env)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "pair_unsupported"
    assert "github.com" in result["description_placeholders"]["repo_url"]
