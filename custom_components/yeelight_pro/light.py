"""Support for light."""
import logging

import voluptuous as vol
from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_RGB_COLOR,
    ATTR_TRANSITION,
    ColorMode,
    LightEntity,
    LightEntityFeature,
)
from homeassistant.components.light import DOMAIN as ENTITY_DOMAIN
from homeassistant.core import callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.entity_platform import async_get_current_platform

from . import (
    Converter,
    XDevice,
    XEntity,
    async_add_setuper,
)
from .core.const import DEFAULT_TRANSITION_TIME

_LOGGER = logging.getLogger(__name__)

_PRESTAGE_SCHEMA = {
    vol.Required(ATTR_COLOR_TEMP_KELVIN): vol.Coerce(int),
    **cv.ENTITY_SERVICE_FIELDS,
}


def setuper(add_entities):
    def setup(device: XDevice, conv: Converter):
        if not (entity := device.entities.get(conv.attr)):
            entity = XLightEntity(device, conv)
        entity.queue_add(add_entities)
    return setup


async def _setup_and_register_service(hass, config, async_add_entities):
    await async_add_setuper(hass, config, ENTITY_DOMAIN, setuper(async_add_entities))
    platform = async_get_current_platform()
    platform.async_register_entity_service(
        "prestage_color_temp", _PRESTAGE_SCHEMA, "async_prestage_color_temp",
    )


async def async_setup_entry(hass, config_entry, async_add_entities):
    await _setup_and_register_service(hass, config_entry, async_add_entities)


async def async_setup_platform(hass, config, async_add_entities, discovery_info=None):
    await _setup_and_register_service(hass, config or discovery_info, async_add_entities)


_LIGHT_FORWARD_ATTRS = frozenset({
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_RGB_COLOR,
    ATTR_TRANSITION,
})


class XLightEntity(XEntity, LightEntity):
    _attr_is_on = None

    def __init__(self, device: XDevice, conv: Converter, option=None):
        super().__init__(device, conv, option)

        # Tracks the last user-intended color mode. async_set_state respects this
        # over incoming gateway data so that, e.g., a CT echo from the gateway
        # does not flip a user who just selected RGB back into COLOR_TEMP.
        self._user_color_mode: ColorMode | None = None

        # Initialize flags first
        self._attr_supported_color_modes = set()
        self._attr_supported_features = LightEntityFeature(0)

        # Supported color modes
        if device.converters.get(ATTR_RGB_COLOR):
            self._attr_supported_color_modes.add(ColorMode.RGB)

        if cov := device.converters.get('color_temp'):
            self._attr_supported_color_modes.add(ColorMode.COLOR_TEMP)
            if hasattr(cov, "mink") and hasattr(cov, "maxk"):
                self._attr_min_color_temp_kelvin = cov.mink
                self._attr_max_color_temp_kelvin = cov.maxk

        if not self._attr_supported_color_modes:
            self._attr_supported_color_modes = (
                {ColorMode.BRIGHTNESS}
                if device.converters.get(ATTR_BRIGHTNESS)
                else {ColorMode.ONOFF}
            )

        if device.converters.get(ATTR_TRANSITION):
            self._attr_supported_features |= LightEntityFeature.TRANSITION

        self._attr_color_mode = None

    def _default_color_mode(self) -> ColorMode | None:
        if len(self._attr_supported_color_modes) == 1:
            return next(iter(self._attr_supported_color_modes))
        return None

    def _clamp_ct_kelvin(self, k: int) -> int:
        lo = getattr(self, "_attr_min_color_temp_kelvin", None)
        hi = getattr(self, "_attr_max_color_temp_kelvin", None)
        return max(lo, min(hi, k)) if lo and hi else k

    @property
    def default_transition(self) -> float:
        """Fade in seconds configured for this gateway (options flow `transition_time`).

        Plumbing only: nothing sends it yet. A default-fade feature should use it
        when a service call carries no ATTR_TRANSITION.
        """
        return getattr(self.device.gateway, 'transition_time', DEFAULT_TRANSITION_TIME)

    @callback
    def async_set_state(self, data: dict):
        super().async_set_state(data)
        if self._name in data:
            self._attr_is_on = data[self._name]
        if ATTR_BRIGHTNESS in data:
            self._attr_brightness = data[ATTR_BRIGHTNESS]
        if ATTR_COLOR_TEMP_KELVIN in data:
            self._attr_color_temp_kelvin = data[ATTR_COLOR_TEMP_KELVIN]
        if ATTR_RGB_COLOR in data:
            self._attr_rgb_color = data[ATTR_RGB_COLOR]

        # Pick the displayed color_mode. Priority:
        # 1. Honor the user's last intent (set in async_turn_on).
        # 2. Otherwise, pick a single mode from this update - RGB wins over CT
        #    so that we don't flip back to CT when the gateway echoes both.
        # 3. Otherwise, fall back to a reasonable default for this device.
        if self._user_color_mode and self._user_color_mode in self._attr_supported_color_modes:
            self._attr_color_mode = self._user_color_mode
        elif ATTR_RGB_COLOR in data and ColorMode.RGB in self._attr_supported_color_modes:
            self._attr_color_mode = ColorMode.RGB
        elif ATTR_COLOR_TEMP_KELVIN in data and ColorMode.COLOR_TEMP in self._attr_supported_color_modes:
            self._attr_color_mode = ColorMode.COLOR_TEMP
        elif not self._attr_color_mode:
            self._attr_color_mode = self._default_color_mode()

    async def async_turn_on(self, **kwargs):
        """Turn the entity on."""
        kwargs[self._name] = True
        if ATTR_RGB_COLOR in kwargs or ATTR_COLOR_TEMP_KELVIN in kwargs:
            self._new_revision('color_temp')  # a failing older prestage must not undo this
        # Record user intent so subsequent gateway echoes don't flip the mode.
        if ATTR_RGB_COLOR in kwargs:
            self._user_color_mode = ColorMode.RGB
            self._attr_color_mode = ColorMode.RGB
        elif ATTR_COLOR_TEMP_KELVIN in kwargs:
            self._user_color_mode = ColorMode.COLOR_TEMP
            self._attr_color_mode = ColorMode.COLOR_TEMP
        elif not self._attr_color_mode:
            self._attr_color_mode = self._default_color_mode()

        return await self.async_turn(kwargs[self._name], **kwargs)

    async def async_turn_off(self, **kwargs):
        """Turn the entity off."""
        return await self.async_turn(False, **kwargs)

    async def async_turn(self, on: bool = True, **kwargs):
        """Turn the entity on/off."""
        # Whitelist HA kwargs to avoid forwarding unknown keys to the gateway.
        # Any future HA attr that collides with a converter `attr` would otherwise
        # be silently written to the device.
        payload = {k: v for k, v in kwargs.items() if k in _LIGHT_FORWARD_ATTRS}
        # HA delivers color temperature as `color_temp_kelvin`, but the device
        # converter is registered as `color_temp` - without this rename the
        # value is silently dropped by XDevice.encode().
        if ATTR_COLOR_TEMP_KELVIN in payload:
            payload['color_temp'] = payload.pop(ATTR_COLOR_TEMP_KELVIN)
        payload[self._name] = on
        revision = self._new_revision(self._name)
        ret = await self.device_send_props(payload)
        if ret:
            self._accept_ack(revision, '_attr_is_on', on)
            if self.added:
                self.async_write_ha_state()
        return ret

    async def async_prestage_color_temp(self, **kwargs):
        """Set color temperature while the light is OFF (no power change)."""
        payload: dict = {}
        revision = None
        previous = (self._attr_color_temp_kelvin, self._attr_color_mode)

        if ATTR_COLOR_TEMP_KELVIN in kwargs:
            k = self._clamp_ct_kelvin(int(kwargs[ATTR_COLOR_TEMP_KELVIN]))

            # Optimization: skip if color temp is already set and light is OFF
            if self._attr_is_on is False and self._attr_color_temp_kelvin == k:
                return True

            payload["color_temp"] = k
            revision = self._new_revision('color_temp')
            self._attr_color_temp_kelvin = k
            self._attr_color_mode = ColorMode.COLOR_TEMP

        if not payload:
            return False

        ret = None
        try:
            ret = await self.device_send_props(payload)
        finally:
            # Not delivered: forget it, or the check above would skip the next try.
            if not ret and self._revisions.get('color_temp') == revision:
                self._attr_color_temp_kelvin, self._attr_color_mode = previous
        if ret and self.added:
            self.async_write_ha_state()
        return ret

    async def async_will_remove_from_hass(self):
        await super().async_will_remove_from_hass()
