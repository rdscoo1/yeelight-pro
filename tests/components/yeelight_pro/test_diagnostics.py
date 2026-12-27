import json
from pathlib import Path

from homeassistant.const import CONF_HOST
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components import yeelight_pro
from custom_components.yeelight_pro.core.const import CONF_GATEWAYS, DOMAIN
from custom_components.yeelight_pro.core.device import (
    DeviceType,
    GatewayDevice,
    LightDevice,
    NodeType,
)
from custom_components.yeelight_pro.core.gateway import ProGateway
from custom_components.yeelight_pro.diagnostics import (
    async_get_config_entry_diagnostics,
)


def _entry():
    return MockConfigEntry(
        domain=DOMAIN,
        title="Gateway",
        entry_id="entry-1",
        data={CONF_HOST: "1.2.3.4"},
        options={},
    )


async def test_diagnostics_without_gateway_returns_entry_and_empty_gateway(hass):
    entry = _entry()
    entry.add_to_hass(hass)

    result = await async_get_config_entry_diagnostics(hass, entry)

    assert result["entry"]["entry_id"] == "entry-1"
    assert result["entry"]["domain"] == DOMAIN
    assert result["entry"]["data"][CONF_HOST] != "1.2.3.4"
    assert result["gateway"] is None


async def test_diagnostics_includes_gateway_statistics_and_devices(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    gateway = ProGateway("1.2.3.4", entry_id=entry.entry_id)
    gateway.setups = {"light": object(), "sensor": object()}
    gateway._last_topology_devices = {100}
    gateway.stats.messages_sent = 3
    gateway.stats.commands_success = 2

    device = LightDevice(
        {
            "id": 100,
            "nt": NodeType.MESH,
            "type": DeviceType.LIGHT_WITH_BRIGHTNESS,
            "n": "Desk Lamp",
        }
    )
    device.prop.update({"o": True, "fv": "1.0.0"})
    gateway.devices[100] = device

    hass.data.setdefault(DOMAIN, {}).setdefault(CONF_GATEWAYS, {})[entry.entry_id] = gateway

    result = await async_get_config_entry_diagnostics(hass, entry)

    assert result["gateway"]["devices_count"] == 1
    assert result["gateway"]["setups_registered"] == ["light", "sensor"]
    assert result["gateway"]["statistics"]["messages_sent"] == 3
    assert result["gateway"]["statistics"]["commands_success"] == 2
    assert result["gateway"]["devices"] == [
        {
            "id": 100,
            "name": "Desk Lamp",
            "type": DeviceType.LIGHT_WITH_BRIGHTNESS,
            "pid": None,
            "nt": NodeType.MESH,
            "online": True,
            "firmware_version": "1.0.0",
            "converters": ["light", "delay", "delayoff", "transition", "brightness"],
            "entities": [],
        }
    ]


async def test_diagnostics_redacts_host_values(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    gateway = ProGateway("1.2.3.4", entry_id=entry.entry_id)
    hass.data.setdefault(DOMAIN, {}).setdefault(CONF_GATEWAYS, {})[entry.entry_id] = gateway

    result = await async_get_config_entry_diagnostics(hass, entry)

    assert result["entry"]["data"][CONF_HOST] != "1.2.3.4"
    assert result["gateway"]["host"] != "1.2.3.4"


async def test_export_has_anonymous_metrics_and_leaks_no_address(hass):
    host = "192.0.2.7"
    entry = MockConfigEntry(
        domain=DOMAIN, title=host, unique_id=host, entry_id="entry-1", data={CONF_HOST: host}
    )
    entry.add_to_hass(hass)
    gateway = ProGateway("gw.example", entry_id=entry.entry_id)
    gateway.device = GatewayDevice(gateway)
    gateway.devices[gateway.device.id] = gateway.device
    lamp = LightDevice(
        {"id": 987654, "nt": NodeType.MESH, "type": DeviceType.LIGHT, "n": "Bedroom"}
    )
    gateway.devices[lamp.id] = lamp
    gateway.stats.last_error = "Connect call failed ('198.51.100.9', 65443) gw.example"
    control = gateway.stats.control
    control.finish(control.begin(lamp.id, {"p": True}), "not_sent")
    hass.data.setdefault(DOMAIN, {}).setdefault(CONF_GATEWAYS, {})[entry.entry_id] = gateway

    result = await async_get_config_entry_diagnostics(hass, entry)

    text = json.dumps(result)  # the download is plain JSON
    for secret in (host, "gw.example", "198.51.100.9"):
        assert secret not in text
    metrics = result["metrics"]
    assert metrics["schema_version"] == 1
    assert metrics["mode"] == "baseline"
    manifest = json.loads(
        (Path(yeelight_pro.__file__).parent / "manifest.json").read_text(encoding="utf-8")
    )
    assert metrics["integration_version"] == manifest["version"]
    assert metrics["period_id"] == control.period_id
    assert metrics["uptime_seconds"] >= 0
    assert metrics["snapshot_at"].endswith("+00:00")
    # The block on its own names nothing: no device ids, names or entry id.
    alone = json.dumps(metrics)
    for private in ("987654", "Bedroom", "entry-1"):
        assert private not in alone
    (label,) = metrics["devices"]
    assert result["gateway"]["device_labels"] == {label: lamp.id}

    # The same label after a restart.
    restarted = ProGateway("gw.example", entry_id=entry.entry_id)
    restarted.stats.control.begin(lamp.id, {"p": True})
    hass.data[DOMAIN][CONF_GATEWAYS][entry.entry_id] = restarted
    again = (await async_get_config_entry_diagnostics(hass, entry))["metrics"]
    assert list(again["devices"]) == [label]
    assert again["period_id"] != metrics["period_id"]


def test_metrics_stay_out_of_sensor_attributes():
    """Sensor attributes go to the Recorder every minute."""
    gateway = ProGateway("gw.example")
    assert "control" not in gateway.diagnostics
    assert "control" not in gateway.stats.to_dict()
