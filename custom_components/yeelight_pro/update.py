"""Support for firmware update."""
import logging

from homeassistant.components.update import DOMAIN as ENTITY_DOMAIN
from homeassistant.components.update import (
    UpdateDeviceClass,
    UpdateEntity,
    UpdateEntityFeature,
)
from homeassistant.const import EntityCategory
from homeassistant.core import callback

from . import (
    Converter,
    XDevice,
    XEntity,
    platform_setup_factory,
)

_LOGGER = logging.getLogger(__name__)


def setuper(add_entities):
    def setup(device: XDevice, conv: Converter):
        if not (entity := device.entities.get(conv.attr)):
            entity = XUpdateEntity(device, conv)
        entity.queue_add(add_entities)
    return setup


async_setup_entry, async_setup_platform = platform_setup_factory(ENTITY_DOMAIN, setuper)


class XUpdateEntity(XEntity, UpdateEntity):
    """Gateway firmware. Only GatewayDevice has a `firmware` converter."""

    _attr_device_class = UpdateDeviceClass.FIRMWARE
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_supported_features = UpdateEntityFeature(0)

    def __init__(self, device: XDevice, conv: Converter, option=None):
        super().__init__(device, conv, option)
        self._attr_name = 'Gateway Firmware'
        self._attr_installed_version = device.firmware_version
        self._attr_latest_version = device.firmware_version
        self._new_version = None

    @callback
    def async_set_state(self, data: dict):
        """Update firmware state."""
        if 'firmware_version' in data:
            self._attr_installed_version = data['firmware_version']
        if 'new_firmware_version' in data:
            self._new_version = data['new_firmware_version']
            self._attr_latest_version = data['new_firmware_version']
        if data.get('firmware_update_available') and self._new_version:
            self._attr_latest_version = self._new_version

    @property
    def available(self) -> bool:
        """Always available, so the installed version stays visible while offline."""
        return True
