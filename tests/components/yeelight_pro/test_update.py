from custom_components.yeelight_pro.core.converters.base import Converter
from custom_components.yeelight_pro.core.device import GatewayDevice
from custom_components.yeelight_pro.core.gateway import ProGateway
from custom_components.yeelight_pro.update import XUpdateEntity, setuper


def _gateway_device(hass):
    gateway = ProGateway("1.2.3.4", hass=hass, entry_id="entry-1")
    device = GatewayDevice(gateway)
    device.hass = hass
    device.gateways.append(gateway)
    return device


def test_update_setuper_creates_gateway_firmware_entity(hass):
    added = []
    device = _gateway_device(hass)
    setup = setuper(added.extend)

    setup(device, Converter("firmware", "update"))

    assert len(added) == 1
    assert isinstance(added[0], XUpdateEntity)
    assert added[0]._attr_name == "Gateway Firmware"
    assert device.entities["firmware"] is added[0]


def test_update_entity_tracks_installed_and_latest_versions(hass):
    entity = XUpdateEntity(_gateway_device(hass), Converter("firmware", "update"))

    entity.async_set_state(
        {
            "firmware_version": "1.0.1",
            "new_firmware_version": "1.0.2",
            "firmware_update_available": True,
        }
    )

    assert entity.installed_version == "1.0.1"
    assert entity.latest_version == "1.0.2"


def test_gateway_update_entity_is_always_available(hass):
    entity = XUpdateEntity(_gateway_device(hass), Converter("firmware", "update"))

    assert entity.available is True
