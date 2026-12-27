"""A late ACK must not overwrite newer state. Order is driven by events, not sleeps."""

import asyncio

import pytest
from homeassistant.components.light import ColorMode
from homeassistant.exceptions import HomeAssistantError

from custom_components.yeelight_pro.core.device import (
    DeviceType,
    LightDevice,
    NodeType,
    SwitchPanelDevice,
)
from custom_components.yeelight_pro.core.gateway import GatewayStatistics
from custom_components.yeelight_pro.light import XLightEntity
from custom_components.yeelight_pro.number import XNumberEntity
from custom_components.yeelight_pro.switch import XSwitchEntity


class HeldGateway:
    """Fake gateway whose replies are released by the test, in any order."""

    host = "gw"
    entry_id = "entry"
    link_down = False
    device = None

    def __init__(self):
        self.stats = GatewayStatistics()
        self.pending = []

    async def send(self, method, wait_result=True, **kwargs):
        reply = asyncio.get_running_loop().create_future()
        self.pending.append((kwargs["nodes"][0]["set"], reply))
        return await reply

    async def setup_entity(self, domain, device, conv):
        """Tests attach their own entities."""

    async def next_send(self, count):
        while len(self.pending) < count:
            await asyncio.sleep(0)

    def ack(self, index, reply=None):
        self.pending[index][1].set_result({"result": "ok"} if reply is None else reply)


def attach(device, entity_cls, attr, monkeypatch):
    entity = entity_cls(device, device.converters[attr])
    entity.added = True
    entity.written = []
    monkeypatch.setattr(
        entity,
        "async_write_ha_state",
        lambda: entity.written.append(getattr(entity, "is_on", None)),
    )
    return entity


@pytest.fixture
async def gateway():
    return HeldGateway()


@pytest.fixture
async def lamp(gateway):
    device = LightDevice(
        {
            "id": 1,
            "nt": NodeType.MESH,
            "type": DeviceType.LIGHT_WITH_ZOOM_CT,
            "n": "Lamp",
        }
    )
    device.gateways.append(gateway)
    yield device
    await device.async_cancel_verify_task()


@pytest.fixture
async def light(lamp, monkeypatch):
    return attach(lamp, XLightEntity, "light", monkeypatch)


async def test_late_ack_does_not_undo_a_newer_power_report(gateway, lamp, light):
    turn_on = asyncio.create_task(light.async_turn_on())
    await gateway.next_send(1)
    await lamp.prop_changed({"id": 1, "params": {"p": True}})
    await lamp.prop_changed({"id": 1, "params": {"p": False}})  # pressed at the wall
    gateway.ack(0)
    assert await turn_on

    assert light.is_on is False
    assert light.written[-1] is False


async def test_late_ack_of_an_older_command_does_not_undo_a_newer_one(gateway, light):
    turn_on = asyncio.create_task(light.async_turn_on())
    await gateway.next_send(1)
    turn_off = asyncio.create_task(light.async_turn_off())
    await gateway.next_send(2)
    gateway.ack(1)
    assert await turn_off
    gateway.ack(0)
    assert await turn_on

    assert light.is_on is False
    assert light.written[-1] is False


async def test_brightness_only_report_does_not_block_power_on_ack(gateway, lamp, light):
    light._attr_is_on = False
    turn_on = asyncio.create_task(light.async_turn_on(brightness=128))
    await gateway.next_send(1)
    await lamp.prop_changed({"id": 1, "params": {"l": 50}})
    assert light.is_on is False
    gateway.ack(0)
    assert await turn_on

    assert light.is_on is True  # published on the ACK, without waiting for a report
    assert light.written[-1] is True


async def test_channels_of_one_panel_are_independent(gateway, monkeypatch):
    panel = SwitchPanelDevice(
        {"id": 2, "nt": NodeType.MESH, "type": DeviceType.SWITCH_PANEL, "n": "Panel"}
    )
    panel.prop = {"params": {"1-sp": False, "2-sp": False}}
    panel.setup_converters()
    panel.gateways.append(gateway)
    first = attach(panel, XSwitchEntity, "switch1", monkeypatch)
    second = attach(panel, XSwitchEntity, "switch2", monkeypatch)

    on1 = asyncio.create_task(first.async_turn_on())
    await gateway.next_send(1)
    on2 = asyncio.create_task(second.async_turn_on())
    await gateway.next_send(2)
    await panel.prop_changed({"id": 2, "params": {"2-sp": True}})
    await panel.prop_changed({"id": 2, "params": {"2-sp": False}})
    gateway.ack(1)
    gateway.ack(0)
    assert await on1 and await on2

    assert first.is_on is True  # the other channel's reports are not news for this one
    assert second.is_on is False
    await panel.async_cancel_verify_task()


async def test_late_ack_does_not_undo_a_newer_number_report(gateway, lamp, monkeypatch):
    number = attach(lamp, XNumberEntity, "angel", monkeypatch)
    write = asyncio.create_task(number.async_set_native_value(30))
    await gateway.next_send(1)
    await lamp.prop_changed({"id": 1, "params": {"angel": 10}})
    gateway.ack(0)
    assert await write

    assert number.native_value == 10


async def test_late_prestage_ack_does_not_undo_a_newer_temperature(
    gateway, lamp, light
):
    light._attr_is_on = False
    prestage = asyncio.create_task(
        light.async_prestage_color_temp(color_temp_kelvin=3000)
    )
    await gateway.next_send(1)
    await lamp.prop_changed({"id": 1, "params": {"ct": 5000}})
    gateway.ack(0)
    assert await prestage

    assert light.color_temp_kelvin == 5000
    assert light.is_on is False


async def test_failed_prestage_is_not_remembered_as_done(gateway, light):
    """The lamp never got 3000 K, so asking again must send again."""
    light._attr_is_on = False
    light._attr_color_temp_kelvin = 4000
    prestage = asyncio.create_task(
        light.async_prestage_color_temp(color_temp_kelvin=3000)
    )
    await gateway.next_send(1)
    gateway.ack(0, {})
    with pytest.raises(HomeAssistantError):
        await prestage
    assert light.color_temp_kelvin == 4000

    again = asyncio.create_task(light.async_prestage_color_temp(color_temp_kelvin=3000))
    await asyncio.wait_for(gateway.next_send(2), 1)
    gateway.ack(1)
    assert await again
    assert light.color_temp_kelvin == 3000


async def test_failed_prestage_keeps_a_newer_report(gateway, lamp, light):
    light._attr_is_on = False
    light._attr_color_temp_kelvin = 4000
    prestage = asyncio.create_task(
        light.async_prestage_color_temp(color_temp_kelvin=3000)
    )
    await gateway.next_send(1)
    await lamp.prop_changed({"id": 1, "params": {"ct": 5000}})
    prestage.cancel()
    with pytest.raises(asyncio.CancelledError):
        await prestage

    assert light.color_temp_kelvin == 5000


async def test_failed_prestage_does_not_undo_a_newer_color_choice(gateway, light):
    light._attr_supported_color_modes = {ColorMode.RGB, ColorMode.COLOR_TEMP}
    light._attr_is_on = False
    prestage = asyncio.create_task(
        light.async_prestage_color_temp(color_temp_kelvin=3000)
    )
    await gateway.next_send(1)
    turn_on = asyncio.create_task(light.async_turn_on(rgb_color=(255, 0, 0)))
    await gateway.next_send(2)
    gateway.ack(0, {})
    with pytest.raises(HomeAssistantError):
        await prestage
    assert light.color_mode == ColorMode.RGB
    gateway.ack(1)
    assert await turn_on


async def test_only_an_ack_that_would_change_newer_state_counts_as_stale(
    gateway, lamp, light
):
    turn_on = asyncio.create_task(light.async_turn_on())
    await gateway.next_send(1)
    await lamp.prop_changed({"id": 1, "params": {"p": True}})
    gateway.ack(0)
    assert await turn_on
    assert gateway.stats.control.stale_acks_ignored == 0

    turn_on = asyncio.create_task(light.async_turn_on())
    await gateway.next_send(2)
    await lamp.prop_changed({"id": 1, "params": {"p": False}})
    gateway.ack(1)
    assert await turn_on
    assert gateway.stats.control.stale_acks_ignored == 1
