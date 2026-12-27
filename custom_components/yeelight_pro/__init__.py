"""The component."""
import asyncio
import inspect
import json
import logging

import homeassistant.helpers.config_validation as cv
import homeassistant.helpers.device_registry as dr
import voluptuous as vol
from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_HOST,
    EVENT_HOMEASSISTANT_STOP,
    SERVICE_RELOAD,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import discovery
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import DeviceInfo, Entity
from homeassistant.helpers.reload import (
    async_integration_yaml_config,
    async_reload_integration_platforms,
)
from homeassistant.helpers.service import async_register_admin_service

from .core.const import (
    CONF_GATEWAYS,
    DEFAULT_NAME,
    DOMAIN,
    SUPPORTED_DOMAINS,
)
from .core.converters.base import Converter
from .core.device import GatewayDevice, XDevice
from .core.gateway import ProGateway
from .core.metrics import metrics_of

_LOGGER = logging.getLogger(__name__)

GATEWAY_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST): cv.string,
    },
    extra=vol.ALLOW_EXTRA,
)

CONFIG_SCHEMA = vol.Schema(
    {
        DOMAIN: vol.Schema(
            {
                vol.Optional(CONF_GATEWAYS): vol.All(cv.ensure_list, [GATEWAY_SCHEMA]),
            },
        ),
    },
    extra=vol.ALLOW_EXTRA,
)


def init_integration_data(hass):
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN].setdefault(CONF_GATEWAYS, {})


async def async_setup(hass: HomeAssistant, hass_config: dict):
    init_integration_data(hass)

    gws = hass_config.get(DOMAIN, {}).get(CONF_GATEWAYS) or []
    for gwc in gws:
        host = gwc.get(CONF_HOST)
        if not host:
            continue
        gtw = await get_gateway_from_config(hass, gwc)
        gwc['gateway'] = gtw
        hass.data[DOMAIN][CONF_GATEWAYS][host] = gtw

        await asyncio.gather(
            *[
                discovery.async_load_platform(hass, domain, DOMAIN, gwc, gwc)
                for domain in SUPPORTED_DOMAINS
            ]
        )
        await gtw.start()

    ComponentServices(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry):
    init_integration_data(hass)
    await hass.config_entries.async_forward_entry_setups(entry, SUPPORTED_DOMAINS)

    if gtw := await get_gateway_from_config(hass, entry):
        await gtw.start()
        # Register cleanup on HA stop (unregistered automatically on entry unload)
        entry.async_on_unload(
            hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, gtw.stop)
        )
        # Note: async_unload_entry handles stop() on entry unload/reload
    
    # Listen for options updates to restart gateway with new config
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry):
    """Handle options update - restart gateway with new configuration."""
    _LOGGER.debug('Config entry updated, reloading: %s', entry.entry_id)
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(entry, SUPPORTED_DOMAINS)
    if unload_ok:
        gtw = hass.data[DOMAIN][CONF_GATEWAYS].pop(entry.entry_id, None)
        if gtw:
            await gtw.stop()
    return unload_ok


async def async_remove_config_entry_device(hass: HomeAssistant, entry: ConfigEntry, device: dr.DeviceEntry):
    """Allow removing a device from the UI; Home Assistant removes it."""
    return True


async def async_add_setuper(hass: HomeAssistant, config, domain, setuper):
    gtw = await get_gateway_from_config(hass, config)
    if isinstance(gtw, ProGateway):
        gtw.add_setup(domain, setuper)


def platform_setup_factory(entity_domain: str, setuper_fn):
    """Generate async_setup_entry and async_setup_platform for a platform.

    Eliminates identical boilerplate across all 9 entity platform modules.
    """
    async def async_setup_entry(hass, config_entry, async_add_entities):
        await async_add_setuper(hass, config_entry, entity_domain, setuper_fn(async_add_entities))

    async def async_setup_platform(hass, config, async_add_entities, discovery_info=None):
        await async_add_setuper(hass, config or discovery_info, entity_domain, setuper_fn(async_add_entities))

    return async_setup_entry, async_setup_platform


async def get_gateway_from_config(hass, config, renew=False):
    if isinstance(config, ConfigEntry):
        cfg = {
            **config.data,
            **config.options,
            'hass': hass,
            'entry_id': config.entry_id,
            'config_entry': config,
        }
    else:
        cfg = {
            **config,
            'hass': hass,
            'entry_id': config.get(CONF_HOST),
        }
    if not (eid := cfg.get('entry_id')):
        _LOGGER.warning('Config invalid: %s', cfg)
        return None
    host = cfg.pop(CONF_HOST, None)
    if renew:
        return ProGateway(host, **cfg)
    gtw = hass.data[DOMAIN][CONF_GATEWAYS].get(eid)
    if not gtw:
        gtw = ProGateway(host, **cfg)
        hass.data[DOMAIN][CONF_GATEWAYS][eid] = gtw
    return gtw


class ComponentServices:
    def __init__(self, hass: HomeAssistant):
        self.hass = hass

        async_register_admin_service(
            hass, DOMAIN, SERVICE_RELOAD, self.handle_reload_config,
        )

        async_register_admin_service(
            hass, DOMAIN, 'send_command', self.async_send_command,
            schema=vol.Schema({
                vol.Required(CONF_HOST): cv.string,
                vol.Required('method'): cv.string,
                vol.Optional('params', default={}): dict,
                vol.Optional('result'): object,
                vol.Optional('throw', default=True): cv.boolean,
            }),
        )

        async_register_admin_service(
            hass, DOMAIN, 'mock_incoming_message', self.async_mock_incoming_message,
            schema=vol.Schema({
                vol.Optional(CONF_HOST): cv.string,
                vol.Required('message'): cv.string,
            }),
        )

        hass.services.async_register(
            DOMAIN, 'remove_stale_devices', self.async_remove_stale_devices,
            schema=vol.Schema({
                vol.Optional(CONF_HOST): cv.string,
                vol.Optional('dry_run', default=False): cv.boolean,
            }),
        )


    async def handle_reload_config(self, call):
        config = await async_integration_yaml_config(self.hass, DOMAIN)
        if not config or DOMAIN not in config:
            return
        current_entries = self.hass.config_entries.async_entries(DOMAIN)
        reload_tasks = [
            self.hass.config_entries.async_reload(entry.entry_id)
            for entry in current_entries
        ]
        await asyncio.gather(*reload_tasks)
        await async_reload_integration_platforms(self.hass, DOMAIN, SUPPORTED_DOMAINS)

    async def async_send_command(self, call):
        dat = call.data
        gip = dat.get(CONF_HOST)

        gtw: ProGateway | None = None
        for g in self.hass.data[DOMAIN][CONF_GATEWAYS].values():
            if not isinstance(g, ProGateway):
                continue
            if not gip or g.host == gip:
                gtw = g
                break

        if not gtw:
            _LOGGER.warning("Gateway %s not found.", gip)
            return

        method = dat.get("method") or "gateway_post.event"
        params = dat.get("params") or {}
        rdt = dat.get("result")

        try:
            ret = await gtw.send(method, wait_result=True, params=params)
        except Exception as err:  # noqa: BLE001
            rdt = repr(err)
        else:
            if not rdt:
                rdt = ret

        if dat.get("throw", True):
            persistent_notification.async_create(
                self.hass,
                f"{rdt}",
                "Yeelight Pro command result",
                f"{DOMAIN}-debug",
            )

        self.hass.bus.async_fire(
            f"{DOMAIN}.send_command",
            {
                "host": gip,
                "method": method,
                "params": params,
                "result": rdt,
            },
        )
        return rdt

    async def async_mock_incoming_message(self, call):
        dat = call.data or {}
        gip = dat.get(CONF_HOST)
        gtw = None
        for g in self.hass.data[DOMAIN][CONF_GATEWAYS].values():
            if not isinstance(g, ProGateway):
                continue
            if g.host == gip or not gip:
                gtw = g
                break
        if not gtw:
            _LOGGER.warning('Gateway %s not found.', gip)
            return False
        message = dat['message']

        try:
            msg = json.loads(message)
        except (json.JSONDecodeError, TypeError) as exc:
            title = 'Yeelight Pro mock incoming message'
            err_info = f'❌ Invalid JSON: {exc}\n\n'
            err_info += f'Input: {message}\n\n'
            err_info += '✅ Example: {"id": 8218, "method": "gateway_post.event", "nodes": [{"params": {}, "value": "motion.false", "id": 301809111, "nt": 2}]}\n'
            persistent_notification.async_create(
                self.hass, err_info, title=title, notification_id=f'{DOMAIN}-debug',
            )
            return False
                
        if not isinstance(msg, dict):
            title = 'Yeelight Pro mock incoming message'
            err_info = f'❌ Expected a JSON object, got {type(msg).__name__}\n\n'
            err_info += '✅ Example: {"id": 8218, "method": "gateway_post.event", "nodes": [{"params": {}, "value": "motion.false", "id": 301809111, "nt": 2}]}\n'
            persistent_notification.async_create(
                self.hass, err_info, title=title, notification_id=f'{DOMAIN}-debug',
            )
            return False
        message = json.dumps(msg)
        _LOGGER.info('Mock message: %s', message)
        await gtw.on_message(message.encode('utf-8'))

    async def async_remove_stale_devices(self, call):
        """Remove devices that are no longer in gateway topology.

        Note: registry identifiers may use any of three legacy prefix
        conventions (entry_id, host, config-entry unique_id). We strip whichever
        one matches and use the remaining suffix as the canonical device id -
        this is intentional registry-format migration support, not new code.
        """
        dat = call.data or {}
        gip = dat.get(CONF_HOST)
        dry_run = dat.get('dry_run', False)

        removed_devices = []
        skipped_hosts = []
        device_registry = dr.async_get(self.hass)

        for gtw in self.hass.data[DOMAIN][CONF_GATEWAYS].values():
            if not isinstance(gtw, ProGateway):
                continue
            if gip and gtw.host != gip:
                continue
            if not gtw.last_topology_device_ids:
                # No topology this session (gateway offline or still starting):
                # an empty device list would mark every device as stale.
                skipped_hosts.append(gtw.host)
                continue

            current_device_ids = set(gtw.devices.keys())
            gateway_identity_keys = {
                str(key)
                for key in (
                    getattr(getattr(gtw, "device", None), "id", None),
                    gtw.host,
                    gtw.entry_id,
                    _gateway_registry_key(gtw),
                )
                if key is not None
            }

            prefixes = tuple(
                p for p in (_gateway_registry_key(gtw), gtw.host, gtw.entry_id) if p
            )

            for device_entry in dr.async_entries_for_config_entry(
                device_registry, gtw.entry_id
            ):
                # One device can carry identifiers of several formats. It is stale
                # only if none of them is known any more, and is removed once.
                device_ids = []
                for domain, device_uid, *_ in device_entry.identifiers:
                    if domain != DOMAIN:
                        continue
                    device_id_part = device_uid
                    for prefix in prefixes:
                        if device_uid.startswith(f"{prefix}-"):
                            device_id_part = device_uid[len(prefix) + 1:]
                            break

                    try:
                        device_ids.append(int(device_id_part))
                    except ValueError:
                        device_ids.append(device_id_part)

                if not device_ids or any(
                    device_id in current_device_ids or str(device_id) in gateway_identity_keys
                    for device_id in device_ids
                ):
                    continue

                removed_devices.append({
                    'name': device_entry.name,
                    # Prefer the bare node id over an identifier with an unknown prefix.
                    'id': next((i for i in device_ids if isinstance(i, int)), device_ids[0]),
                    'device_id': device_entry.id,
                })
                if not dry_run:
                    device_registry.async_remove_device(device_entry.id)

        result_msg = f"{'Would remove' if dry_run else 'Removed'} {len(removed_devices)} stale device(s)"
        if removed_devices:
            device_list = "\n".join([f"- {d['name']} (ID: {d['id']})" for d in removed_devices])
            result_msg += f":\n{device_list}"
        if skipped_hosts:
            result_msg += (
                f"\n\nSkipped {', '.join(skipped_hosts)}: no device list from the "
                "gateway yet. Try again once it is connected."
            )

        persistent_notification.async_create(
            self.hass,
            result_msg,
            title="Yeelight Pro Stale Devices",
            notification_id=f"{DOMAIN}-stale-devices",
        )

        return {
            'removed': removed_devices,
            'count': len(removed_devices),
            'skipped': skipped_hosts,
        }
        
def _gateway_registry_key(gateway) -> str:
    """Return the stable registry identity for a gateway."""
    if gateway is None:
        return "gw"

    config_entry = getattr(gateway, "config_entry", None)
    unique_id = getattr(config_entry, "unique_id", None)
    if unique_id:
        return str(unique_id)

    if getattr(gateway, "host", None):
        return str(gateway.host)

    if getattr(gateway, "entry_id", None):
        return str(gateway.entry_id)

    return "gw"


def _device_registry_key(device, gateway_key: str) -> str:
    """Return the stable registry identity component for a device."""
    if isinstance(device, GatewayDevice):
        return gateway_key
    return str(device.id)


def _device_identifier(device, gateway_key: str) -> tuple[str, str]:
    """Return the canonical (DOMAIN, uid) tuple used in DeviceInfo.identifiers.

    Single source of truth - used both when registering devices via XEntity
    and when reconciling the registry in async_remove_stale_devices.
    """
    return (DOMAIN, f"{gateway_key}-{_device_registry_key(device, gateway_key)}")


def _optional_str(value) -> str | None:
    """Return value as a string for device registry fields, keeping None.

    The gateway reports pid, type and firmware version as integers, but the
    device registry only accepts strings for model/sw_version/hw_version.
    """
    if value is None:
        return None
    return str(value)


def _device_fields(device, gateway_key: str) -> dict:
    """Return the DeviceInfo fields of a device, without its link to the gateway."""
    return {
        'identifiers': {_device_identifier(device, gateway_key)},
        'name': device.name,
        'model': str(device.pid or device.type or ''),
        'sw_version': _optional_str(device.firmware_version),
        'manufacturer': DEFAULT_NAME,
    }


# Home Assistant is replacing via_device (removed in 2027.8) with via_device_id.
# The oldest supported versions only know the former.
_HAS_VIA_DEVICE_ID = (
    'via_device_id' in inspect.signature(dr.DeviceRegistry.async_get_or_create).parameters
)
_HAS_LOOKUP_BY_ENTRY = hasattr(dr.DeviceRegistry, 'async_get_device_by_identifier')


@callback
def _find_device(hass: HomeAssistant, entry_id: str, identifier: tuple[str, str]):
    """Return the config entry's device with this identifier, if registered."""
    registry = dr.async_get(hass)
    if _HAS_LOOKUP_BY_ENTRY:
        return registry.async_get_device_by_identifier(identifier, entry_id)
    device = registry.async_get_device(identifiers={identifier})
    return device if device and entry_id in device.config_entries else None


@callback
def _register_gateway_device(gateway) -> None:
    """Put the gateway into the registry if it is missing, so children can link to it."""
    parent = gateway.device
    entry = gateway.config_entry
    if parent is None or entry is None:
        return
    hass = gateway.hass
    if hass.config_entries.async_get_entry(entry.entry_id) is None:
        return
    key = _gateway_registry_key(gateway)
    if _find_device(hass, entry.entry_id, _device_identifier(parent, key)) is None:
        dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id, **_device_fields(parent, key)
        )


@callback
def _gateway_link(device) -> dict:
    """Return the DeviceInfo field linking a device to its gateway.

    Empty when there is nothing to link to: leaving the field out keeps the link
    already stored in the registry, while None would clear it.
    """
    gateway = device.gateway
    parent = gateway.device
    if parent is None or parent is device:
        return {}
    key = _gateway_registry_key(gateway)
    identifier = _device_identifier(parent, key)
    entry = _find_device(gateway.hass, gateway.config_entry.entry_id, identifier)
    if entry is None or _device_identifier(device, key) in entry.identifiers:
        return {}
    return {'via_device_id': entry.id} if _HAS_VIA_DEVICE_ID else {'via_device': identifier}


class XEntity(Entity):
    added = False
    _attr_should_poll = False

    def __init__(self, device: XDevice, conv: Converter, option=None):
        self.device = device
        self.hass = device.hass
        self._name = conv.attr
        self._option = option or {}
        self._attr_available = device.online if device.online is not None else True
        self._attr_name = f'{device.name} {conv.attr}'.strip()

        gateway = device.gateway
        gw_id = _gateway_registry_key(gateway)
        device_registry_key = _device_registry_key(device, gw_id)

        # Migration: prefer the legacy unique_id when an existing registry entry
        # is already using it. This keeps users' history intact across the
        # uid-format change. New installs always get the new uid.
        old_uid = f"{device.id}-{self._name}"
        new_uid = f"{gw_id}-{device_registry_key}-{self._name}"
        self._attr_unique_id = new_uid

        if conv.domain and self.hass is not None and hasattr(self.hass, 'data'):
            try:
                registry = er.async_get(self.hass)
            except (KeyError, AttributeError):
                # Registry not available (e.g. tests without full hass).
                registry = None
            if registry is not None:
                existing = registry.async_get_entity_id(conv.domain, DOMAIN, old_uid)
                if existing:
                    self._attr_unique_id = old_uid

        self._attr_has_entity_name = True
        self._attr_icon = self._option.get('icon')
        self._attr_entity_picture = self._option.get('picture')
        self._attr_device_class = self._option.get('class') or conv.device_class
        self._attr_native_unit_of_measurement = conv.unit_of_measurement
        self._attr_entity_category = self._option.get('category')
        self._attr_translation_key = self._option.get('translation_key', conv.attr)

        self._attr_device_info = DeviceInfo(**_device_fields(device, gw_id))
        self._attr_extra_state_attributes = {}
        self._vars = {}
        self._queued_for_add = False
        # attr -> number of the latest command or report about it (see _accept_ack).
        self._revisions: dict[str, int] = {}
        self.subscribed_attrs = device.subscribe_attrs(conv)
        device.entities[conv.attr] = self

        _LOGGER.debug('Entity created: %s uid=%s dev=%s', conv.domain, self._attr_unique_id, device.id)

    def queue_add(self, add_entities) -> None:
        """Queue entity addition exactly once until async_added_to_hass runs."""
        if self.added or self._queued_for_add:
            return
        self._queued_for_add = True
        gateway = self.device.gateway
        if isinstance(gateway, ProGateway) and self.device is not gateway.device:
            _register_gateway_device(gateway)
        add_entities([self])

    @property
    def device_info(self) -> DeviceInfo | None:
        """Describe the device; resolved when Home Assistant asks, so ids are current."""
        gateway = self.device.gateway
        if gateway is None:
            return self._attr_device_info
        if getattr(gateway, 'config_entry', None) is None:
            return None  # YAML setup: devices need a config entry
        return DeviceInfo(
            **_device_fields(self.device, _gateway_registry_key(gateway)),
            **_gateway_link(self.device),
        )

    async def async_added_to_hass(self):
        if hasattr(self, 'async_get_last_state'):
            state = await self.async_get_last_state()
            if state:
                self.async_restore_last_state(state.state, state.attributes)

        self.added = True
        self._queued_for_add = False
        await super().async_added_to_hass()

    async def async_will_remove_from_hass(self):
        self.added = False
        self._queued_for_add = False
        await super().async_will_remove_from_hass()

    @property
    def available(self) -> bool:
        """Unavailable once reconnecting has failed: commands could not reach the device."""
        gateway = self.device.gateway
        return bool(self._attr_available) and (gateway is None or not gateway.link_down)

    @callback
    def async_restore_last_state(self, state: str, attrs: dict):
        """Restore previous state."""
        self._attr_state = state

    @callback
    def async_set_state(self, data: dict):
        """Handle state update from gateway."""
        for attr in self.subscribed_attrs:
            if attr in data:
                self._new_revision(attr)
        if self._name in data:
            self._attr_state = data[self._name]
        if 'available' in data:
            self._attr_available = data['available']
        for k in self.subscribed_attrs:
            if k in data:
                self._attr_extra_state_attributes[k] = data[k]

    @callback
    def _new_revision(self, attr: str) -> int:
        """Note a new command or report about `attr`."""
        self._revisions[attr] = revision = self._revisions.get(attr, 0) + 1
        return revision

    @callback
    def _accept_ack(self, revision: int, field: str, value) -> None:
        """Publish an acknowledged value unless a newer command or report came first."""
        if self._revisions.get(self._name) == revision:
            setattr(self, field, value)
        elif getattr(self, field) != value:
            metrics_of(self.device.gateway).stale_acks_ignored += 1

    async def device_send_props(self, value: dict):
        payload = self.device.encode(value)
        if not payload:
            _LOGGER.warning('%s: Empty payload after encoding %s', self.entity_id, value)
            return False
        ret = await self.device.set_prop(**payload)
        if not ret:
            # Surface it: otherwise the UI toggle just snaps back and automations
            # carry on as if the device had switched.
            raise HomeAssistantError(f'{self.device.name}: gateway did not confirm the command')
        return ret
