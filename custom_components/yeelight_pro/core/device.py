import asyncio
import logging
import time
from collections.abc import Coroutine
from enum import IntEnum
from typing import TYPE_CHECKING, Any

from .converters.base import (
    BrightnessConv,
    ColorRgbConv,
    ColorTempKelvin,
    Converter,
    DurationConv,
    EventConv,
    MotorConv,
    PropBoolConv,
    PropConv,
    PropMapConv,
    SceneConv,
)
from .metrics import metrics_of

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .. import XEntity
    from .gateway import ProGateway

from homeassistant.components.climate import (
    FAN_HIGH,
    FAN_LOW,
    FAN_MEDIUM,
)
from homeassistant.components.climate.const import (
    HVACMode,
)
from homeassistant.components.light import ColorMode

_LOGGER = logging.getLogger(__name__)

# Passive state verification settings.
# Measured gateway_post.prop echo latency on real hardware, over nine command/echo
# pairs: 0.97, 1.50, 1.58, 2.01, 2.16, 2.21, 2.88, 3.31, 4.34 seconds. The tail is
# long because the gateway serialises mesh writes, so the second node of a two-node
# command waits behind the first. Any fixed deadline will sometimes expire before
# the echo - that is why a deadline alone must never be read as "the command
# failed"; see the echo gate in _verify_state_later.
STATE_VERIFY_GRACE = 10.0  # Allow a late report before the final read-back
STATE_VERIFY_TIMEOUT = 8.0  # Seconds to wait for gateway_post.prop before retry
STATE_VERIFY_RETRIES = 2  # Number of retry attempts on state mismatch


def _node_state(node: dict) -> dict:
    """Return a node's state in the flat gateway_post.prop shape.

    Topology-style nodes wrap their state in `prop` (`{"id", "prop": {"o",
    "params"}}`); gateway_post.prop nodes carry it flat (`{"id", "params"}`).
    """
    wrapped = node.get('prop')
    if isinstance(wrapped, dict):
        return {'id': node.get('id'), **wrapped}
    return node


class NodeType(IntEnum):
    GATEWAY = -1
    ROOM = 1
    MESH = 2
    GROUP = 3
    MRSH_GROUP = 4
    HOME = 5
    SCENE = 6


class DeviceType(IntEnum):
    LIGHT = 1
    LIGHT_WITH_BRIGHTNESS = 2
    LIGHT_WITH_COLOR_TEMP = 3
    LIGHT_WITH_COLOR = 4
    CURTAIN = 6
    RELAY_DOUBLE = 7
    VRF = 10
    SWITCH_PANEL = 13
    LIGHT_WITH_ZOOM_CT = 14
    AIR_CONDITIONER = 15
    SWITCH_SENSOR = 128
    MOTION_SENSOR = 129
    MAGNET_SENSOR = 130
    KNOB = 132
    MOTION_WITH_LIGHT = 134
    ILLUMINATION_SENSOR = 135
    TEMPERATURE_HUMIDITY = 136


def _build_device_type_map():
    """Lazy-built registry mapping DeviceType to device class.

    Built on first call (after all classes are defined) to avoid forward-reference issues.
    """
    return {
        DeviceType.LIGHT: LightDevice,
        DeviceType.LIGHT_WITH_BRIGHTNESS: LightDevice,
        DeviceType.LIGHT_WITH_COLOR_TEMP: LightDevice,
        DeviceType.LIGHT_WITH_COLOR: LightDevice,
        DeviceType.LIGHT_WITH_ZOOM_CT: LightDevice,
        DeviceType.SWITCH_PANEL: SwitchPanelDevice,
        DeviceType.RELAY_DOUBLE: RelayDoubleDevice,
        DeviceType.SWITCH_SENSOR: KnobDevice,
        DeviceType.KNOB: KnobDevice,
        DeviceType.MOTION_SENSOR: MotionDevice,
        DeviceType.MOTION_WITH_LIGHT: MotionDevice,
        DeviceType.MAGNET_SENSOR: ContactDevice,
        DeviceType.CURTAIN: CoverDevice,
        DeviceType.AIR_CONDITIONER: ClimateDevice,
    }


_DEVICE_TYPE_MAP = None


class XDevice:
    def __init__(self, node: dict):
        self.hass: HomeAssistant | None = None
        self.id = int(node['id'])
        self.nt = node.get('nt', 0)
        self.pid = node.get('pid')
        self.type = node.get('type', 0)
        self.name = node.get('n', '')
        self.cids = node.get('cids')
        self.prop = {}
        self.entities: dict[str, XEntity] = {}
        self.gateways: list[ProGateway] = []
        self.converters: dict[str, Converter] = {}
        self.setup_converters()
        
        # Passive state verification
        self._expected_state: dict | None = None
        self._verify_task: asyncio.Task | None = None
        # Monotonic time of the last gateway_post.prop for this device. Verification
        # compares against a cache that only these echoes refresh, so the cache is
        # meaningless as evidence until the device has spoken since the command.
        self._prop_echo_at: float = 0.0
        # Bumped on every cancel/reschedule. A verification coroutine carries the
        # epoch it was created under and may only touch shared verification state
        # while that epoch is still current. Task identity cannot be used here:
        # `hass.async_create_task` eager-starts the coroutine, so it runs before
        # `self._verify_task` has been assigned and can never recognise itself.
        self._verify_epoch: int = 0

    def setup_converters(self):
        pass

    def add_converter(self, conv: Converter):
        self.converters[conv.attr] = conv

    def add_converters(self, *args: Converter):
        for conv in args:
            self.add_converter(conv)

    @staticmethod
    async def from_node(gateway: "ProGateway", node: dict):
        nid = node.get('id')
        if nid is None:
            return None
        
        # Handle gateway node (id=0, nt=GATEWAY) to update firmware version
        if node.get('nt') == NodeType.GATEWAY:
            if gateway.device and isinstance(gateway.device, GatewayDevice):
                # Update gateway device properties from topology
                if 'prop' in node:
                    gateway.device.prop.update(node['prop'])
                if 'n' in node:
                    gateway.device.name = node['n']
                _LOGGER.debug('[%s] Gateway node updated: fv=%s', 
                             gateway.host, gateway.device.firmware_version)
                # Trigger entity updates
                await gateway.device.prop_changed(node)
            return gateway.device
        
        if node.get('nt') not in [NodeType.MESH, NodeType.GROUP, NodeType.MRSH_GROUP, NodeType.SCENE]:
            return None
        if dvc := gateway.devices.get(nid):
            if n := node.get('n'):
                dvc.name = n
            # Update device properties from topology
            if 'prop' in node:
                dvc.prop.update(node['prop'])
        else:
            nt = node.get('nt', 0)
            dtype = node.get('type', 0)

            if nt in (NodeType.SCENE,):
                if isinstance(gateway.device, GatewayDevice):
                    await gateway.device.add_scene(node)
                return gateway.device

            global _DEVICE_TYPE_MAP
            if _DEVICE_TYPE_MAP is None:
                _DEVICE_TYPE_MAP = _build_device_type_map()

            if nt in (NodeType.GROUP, NodeType.MRSH_GROUP):
                dvc = GroupDevice(node)
            elif cls := _DEVICE_TYPE_MAP.get(dtype):
                dvc = cls(node)
            else:
                _LOGGER.warning('Unsupported device: %s', node)
                return None
            if gateway.pid == 2:
                await gateway.get_node(dvc.id, wait_result=False)
            # Groups defer entity setup until the topology pass finishes so their
            # capabilities can be derived from real members (see _finalize_groups).
            await gateway.add_device(dvc, setup=not isinstance(dvc, GroupDevice))
        return dvc

    async def prop_changed(self, data: dict, *, source: str = 'device report'):
        # Mark that the device has reported since whatever command is in flight.
        self._prop_echo_at = time.monotonic()
        has_new = False
        for k in data:
            if k not in self.prop:
                has_new = True
                break
        incoming_params = data.get('params')
        existing_params = self.prop.get('params')
        if isinstance(incoming_params, dict) and isinstance(existing_params, dict):
            # Gateways send partial params - merge so previously known
            # channel state (ct, brightness, switch channels, cover cp...) survives.
            existing_params.update(incoming_params)
            self.prop.update({k: v for k, v in data.items() if k != 'params'})
        else:
            self.prop.update(data)
        if has_new:
            self.setup_converters()
            await self.setup_entities()
        self.update(self.decode(data))
        if data.get('params'):
            metrics_of(self.gateway).observe(
                self.id, data['params'], 'read' if source == 'gateway read-back' else 'report',
            )
        
        # Check if this update matches expected state from passive verification
        if self._expected_state:
            actual = data.get('params') or {}
            # Drop every key this echo confirms. A multi-gang panel echoes each
            # channel separately, and a confirmed key that later changes (a press
            # at the wall) is a new intent, not something to correct.
            remaining = self._expected_state['params'] = {
                k: v for k, v in (self._expected_state.get('params') or {}).items()
                if k not in actual or actual[k] != v
            }
            if not remaining:
                started = self._expected_state.get('verification_started_at')
                if started is not None:
                    _LOGGER.debug(
                        '[%s] Late state confirmation after %.3fs via %s: %s',
                        self.id, time.monotonic() - started, source, actual,
                    )
                else:
                    _LOGGER.debug('[%s] State verified via %s', self.id, source)
                metrics_of(self.gateway).settle(self.id, verified=True)
                await self.async_cancel_verify_task()

    async def event_fired(self, data: dict):
        decoded = self.decode_event(data)
        self.update(decoded)
        self._fire_ha_event(data, decoded)
        _LOGGER.debug('Event fired: data=%s decoded=%s', data, decoded)

    def _fire_ha_event(self, raw_data: dict, decoded: dict) -> None:
        """Fire event to Home Assistant event bus."""
        if not self.hass:
            return
        event_type = raw_data.get('value') or raw_data.get('type')
        if not event_type:
            return
        
        from .const import DOMAIN
        event_data = {
            'device_id': self.id,
            'device_name': self.name,
            'device_type': self.type,
            'event_type': event_type,
            'params': raw_data.get('params') or {},
            'decoded': decoded,
        }
        if self.gateway:
            event_data['gateway_host'] = self.gateway.host
        
        self.hass.bus.async_fire(f"{DOMAIN}_event", event_data)

    @property
    def gateway(self):
        if self.gateways:
            return self.gateways[0]
        return None

    @property
    def online(self):
        return self.prop.get('o')

    @property
    def firmware_version(self):
        return self.prop.get('fv')

    @property
    def prop_params(self):
        return self.prop.get('params') or {}

    async def setup_entities(self):
        gateway = self.gateway
        if not gateway:
            return
        if not self.converters:
            _LOGGER.warning('Device has none converters: %s', [type(self), self.id])
            return
        
        # Collect converters that need setup
        pending = [
            conv for conv in self.converters.values()
            if conv.domain and conv.attr not in self.entities
        ]
        
        if not pending:
            return
        
        # Setup all entities in one batch to avoid task storm
        for conv in pending:
            await gateway.setup_entity(conv.domain, self, conv)

    def subscribe_attrs(self, conv: Converter):
        attrs = {conv.attr}
        attrs.update(c.attr for c in self.converters.values() if c.parent == conv.attr)
        return attrs

    def decode(self, value: dict) -> dict:
        """Decode device props for HA."""
        payload = {}
        if 'o' in value:
            payload['available'] = value['o']
        if 'fv' in value:
            payload['firmware_version'] = value['fv']
        if 'nfv' in value:
            payload['new_firmware_version'] = value['nfv']
        if 'fu' in value:
            payload['firmware_update_available'] = value['fu']
        for conv in self.converters.values():
            prop = conv.prop or conv.attr
            data = value
            if isinstance(conv, PropConv):
                data = value.get('params') or {}
            if prop not in data:
                continue
            conv.decode(self, payload, data[prop])
        return payload

    def decode_event(self, data: dict) -> dict:
        """Decode device event for HA."""
        payload = {}
        event = data.get('value') or data.get('type')
        if conv := self.converters.get(event):
            value = data.get('params') or {}
            conv.decode(self, payload, value)
        return payload

    def encode(self, value: dict) -> dict:
        """Encode payload for device."""
        payload = {}
        for conv in self.converters.values():
            if conv.attr not in value:
                continue
            if isinstance(conv, PropConv):
                dat = payload.setdefault('set', {})
            else:
                dat = payload
            conv.encode(self, dat, value[conv.attr])
        return payload

    def update(self, value: dict):
        """Push new state to Hass entities."""
        if not value:
            return
        attrs = set(value.keys())
        has_available = 'available' in value

        for entity in self.entities.values():
            if has_available or (entity.subscribed_attrs & attrs):
                entity.async_set_state(value)
                if entity.added:
                    entity.async_write_ha_state()

    async def get_node(self):
        if not self.gateway:
            return None
        return await self.gateway.send('gateway_get.node', params={'id': self.id})

    def _create_task(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task:
        """Create task on HA loop when available."""
        if self.hass:
            return self.hass.async_create_task(coro)
        return asyncio.create_task(coro)

    def _schedule_verify(self, coro: Coroutine[Any, Any, Any], epoch: int) -> None:
        """Start a verification coroutine and track it as the current one.

        `hass.async_create_task` eager-starts the coroutine, so a chain that
        resolves without ever suspending has already published its own end state
        (`_verify_task = None`) by the time the handle comes back. Storing a
        finished handle over that would resurrect a verification that is over.
        """
        self._verify_task = None
        task = self._create_task(coro)
        if not task.done() and self._verify_epoch == epoch:
            self._verify_task = task

    async def async_cancel_verify_task(self, clear_expected: bool = True) -> None:
        """Cancel the pending verification task, if any."""
        task = self._verify_task
        self._verify_task = None
        # Invalidate any in-flight verification coroutine, including one that is
        # already past its sleep and about to resend a correction.
        self._verify_epoch += 1
        if clear_expected:
            self._expected_state = None
        if not task or task.done() or task is asyncio.current_task():
            # A verification resolved by its own read-back lands here from inside
            # itself; the epoch bump above already ended it, and a task cannot
            # await itself.
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def _read_back(self) -> dict | None:
        """Ask the gateway for this node's current state and apply it.

        A reply delivered as *_post.prop has already been applied by
        on_message; any other reply carrying our node is applied here. The node
        may carry its state flat (`{"id", "params"}`, like gateway_post.prop) or
        wrapped like a topology node (`{"id", "prop": {"o", "params"}}`).
        """
        reply = await self.gateway.get_node(self.id, wait_result=True)
        _LOGGER.debug('[%s] Read-back reply: %s', self.id, reply)
        if not reply:
            _LOGGER.debug('[%s] Read-back got no reply', self.id)
            return
        for node in reply.get('nodes') or []:
            if node.get('id') != self.id:
                continue
            state = _node_state(node)
            if not isinstance(state.get('params'), dict):
                _LOGGER.warning(
                    '[%s] Read-back reply has no params for this device, cannot verify: %s',
                    self.id, node,
                )
                return
            if reply.get('method') not in ('gateway_post.prop', 'device_post.prop'):
                await self.prop_changed(state, source='gateway read-back')
            return state['params']
        _LOGGER.debug('[%s] Read-back reply does not mention this device', self.id)

    async def _verify_state_later(
        self,
        expected: dict,
        retry_cmd: str,
        retry_node: dict,
        attempt: int = 0,
        epoch: int | None = None,
        sent_at: float | None = None,
        started_at: float | None = None,
    ):
        """Passive state verification - waits for gateway_post.prop, retries on mismatch.

        Compares every key of `expected` (the `set` payload) against the merged
        device params. Keys the device never reports are unverifiable and skipped.

        `epoch` is the value of `self._verify_epoch` this chain was scheduled under.
        While it is still current this coroutine owns the shared verification state
        (`_verify_task`, `_expected_state`) and may continue the retry chain; once a
        newer command has bumped the epoch, this run is stale and must touch nothing.

        `sent_at` is the monotonic time the command being verified went out, used to
        tell a real disagreement from an echo that simply has not arrived yet.
        """
        try:
            if epoch is None:
                epoch = self._verify_epoch
            if sent_at is None:
                sent_at = time.monotonic()
            if started_at is None:
                started_at = sent_at
            await asyncio.sleep(STATE_VERIFY_TIMEOUT)

            owns_retry_chain = self._verify_epoch == epoch
            if not owns_retry_chain:
                _LOGGER.debug(
                    '[%s] Verification for %s superseded by a newer command, aborting',
                    self.id, expected,
                )
                return

            if not self._expected_state:
                _LOGGER.debug(
                    '[%s] Verification for %s already resolved, nothing to check',
                    self.id, expected,
                )
                return

            # The echo gate. `prop_params` is refreshed only by gateway_post.prop, so
            # until the device has reported since `sent_at` the cache still holds the
            # pre-command snapshot. Comparing against it then does not measure the
            # command at all - it measures the old state, always "disagrees", and
            # resends. That is how a slow echo became a duplicate command at the
            # light, at a rate of hundreds a day. Silence is not evidence of failure,
            # but it is not evidence of success either: a command the mesh dropped
            # never echoes, while the entity already shows the new state. Ask once.
            # Where `actual` below comes from: the device's own report, or the
            # gateway's answer to a read-back (its cached view of the node).
            source = 'device report'
            if self._prop_echo_at <= sent_at and self.gateway:
                _LOGGER.debug(
                    '[%s] No report %.1fs after command %s, reading state back',
                    self.id, STATE_VERIFY_TIMEOUT, expected,
                )
                source = 'gateway read-back'
                await self._read_back()
                if self._verify_epoch != epoch or not self._expected_state:
                    _LOGGER.debug(
                        '[%s] Verification for %s resolved by read-back', self.id, expected,
                    )
                    return
            if self._prop_echo_at <= sent_at:
                _LOGGER.debug(
                    '[%s] No state report since command %s was sent %.1fs ago; '
                    'nothing to verify against, skipping correction',
                    self.id, expected, STATE_VERIFY_TIMEOUT,
                )
                metrics_of(self.gateway).settle(self.id)
                self._expected_state = None
                self._verify_task = None
                return

            # Only the keys no echo has confirmed yet; `expected` as scheduled may
            # include channels that confirmed and have changed since.
            expected = self._expected_state['params']
            params = self.prop_params
            # Keys the device never echoes in gateway_post.prop are unverifiable
            # and skipped: this retry is only a best-effort net. The real fix for a
            # dropped command is the correct key mapping (Task 1's color_temp rename),
            # not this passive resend.
            reported = {k: params[k] for k in expected if k in params}

            if not reported:
                _LOGGER.debug(
                    '[%s] State unconfirmed after %.1fs: device reported none of %s, skipping retry',
                    self.id, STATE_VERIFY_TIMEOUT, sorted(expected),
                )
                metrics_of(self.gateway).settle(self.id, verified=True)
                self._expected_state = None
                self._verify_task = None
                return

            # Exact equality: correct for discrete keys (p, switch channels) but a
            # device may echo continuous keys (ct, l, c) as snapped/rounded values,
            # which could trigger false-mismatch retries. Flagged for real-device
            # validation; no tolerance logic added deliberately.
            mismatched = {k: v for k, v in reported.items() if v != expected[k]}
            if not mismatched:
                _LOGGER.debug('[%s] State verified after timeout: %s', self.id, reported)
                metrics_of(self.gateway).settle(self.id, verified=True)
                self._expected_state = None
                self._verify_task = None
                return

            if attempt < STATE_VERIFY_RETRIES:
                # A newer command bumps the epoch, which the checks around this
                # yield catch. Give the read loop one chance to deliver an echo that
                # is already on the wire but not yet dispatched: our timer and the
                # socket reader wake in the same batch and the order between them is
                # arbitrary. Without this yield a command the gateway did confirm
                # can still be resent.
                await asyncio.sleep(0)
                if self._verify_epoch != epoch or not self._expected_state:
                    _LOGGER.debug(
                        '[%s] Verification for %s resolved while yielding, skipping resend',
                        self.id, expected,
                    )
                    return

                # A late echo may have caught the state up (and pruned the key).
                fresh = self.prop_params
                expected = self._expected_state['params']
                still_wrong = [
                    k for k in mismatched if k in expected and k in fresh and fresh[k] != expected[k]
                ]
                if not still_wrong:
                    _LOGGER.debug(
                        '[%s] State caught up before correction, skipping resend: %s',
                        self.id, expected,
                    )
                    metrics_of(self.gateway).settle(self.id, verified=True)
                    self._expected_state = None
                    self._verify_task = None
                    return

                if self.gateway:
                    self.gateway.stats.state_mismatches += 1
                _LOGGER.warning(
                    '[%s] %s: state mismatch after %.1fs: expected %s, actual %s '
                    '(from %s), resending %s (retry %d/%d)',
                    self.id, self.name, STATE_VERIFY_TIMEOUT, expected, reported,
                    source, sorted(still_wrong), attempt + 1, STATE_VERIFY_RETRIES,
                )

                if self.gateway:
                    resent_at = time.monotonic()
                    result = await self.gateway.send(
                        retry_cmd,
                        nodes=[{**retry_node, 'set': {k: expected[k] for k in still_wrong}}],
                        command=metrics_of(self.gateway).correcting(self.id, still_wrong),
                        correction=True,
                    )
                    if result:
                        self.gateway.stats.state_corrections += 1
                        _LOGGER.info('[%s] State correction command sent', self.id)

                    # Continue the chain unless a newer command took over while the
                    # correction was in flight.
                    if self._verify_epoch == epoch:
                        self._schedule_verify(
                            self._verify_state_later(
                                expected, retry_cmd, retry_node, attempt + 1, epoch,
                                sent_at=resent_at, started_at=started_at,
                            ),
                            epoch,
                        )
            else:
                # A matching report cancels this task during the grace period.
                self._expected_state['verification_started_at'] = started_at
                _LOGGER.debug(
                    '[%s] Waiting %.1fs for a late report before final read-back: %s',
                    self.id, STATE_VERIFY_GRACE, expected,
                )
                await asyncio.sleep(STATE_VERIFY_GRACE)
                if self._verify_epoch != epoch or not self._expected_state:
                    return
                final = await self._read_back() if self.gateway else None
                if self._verify_epoch != epoch or not self._expected_state:
                    return

                # Never turn cached values missing from the final reply into evidence.
                expected = self._expected_state['params']
                reported = {k: v for k, v in (final or {}).items() if k in expected}
                if any(v != expected[k] for k, v in reported.items()):
                    _LOGGER.error(
                        '[%s] State verification failed after %d retries: expected %s, actual %s. '
                        'Device %r (online=%s) mismatch over %d commands '
                        'and %.1fs; last state from gateway read-back',
                        self.id, STATE_VERIFY_RETRIES, expected, reported,
                        self.name, self.online, STATE_VERIFY_RETRIES + 1,
                        time.monotonic() - started_at,
                    )
                else:
                    _LOGGER.warning(
                        '[%s] State unconfirmed after %.1fs: final read-back missing %s',
                        self.id, time.monotonic() - started_at, sorted(expected),
                    )
                metrics_of(self.gateway).settle(self.id, actual=reported)
                self._expected_state = None
                self._verify_task = None

        except asyncio.CancelledError:
            # Re-raise so the task reports as cancelled. Swallowing it made a
            # cancelled verification look like a completed one, which breaks
            # cooperative cancellation during reload/shutdown. Callers that cancel
            # (async_cancel_verify_task) already absorb it.
            _LOGGER.debug('[%s] Verification for %s cancelled', self.id, expected)
            raise

    async def set_prop(self, **kwargs):
        """Set device properties with passive state verification.
        
        After sending command, schedules verification task that waits for gateway_post.prop.
        If state doesn't match within timeout, automatically retries the command.
        
        Zero overhead: no additional gateway requests in normal case.
        """
        if not self.gateway:
            return None
        
        cmd = kwargs.pop('method', 'gateway_set.prop')
        verify = kwargs.pop('verify', True)
        
        # Everything we asked the device to set is verifiable state.
        expected_params = dict(kwargs.get('set') or {})

        node = {
            'id': self.id,
            'nt': self.nt,
            **kwargs,
        }
        
        control = metrics_of(self.gateway)
        command = None
        expected = None
        if expected_params:
            # Supersede any pending verification BEFORE this command goes out.
            # Cancelling afterwards left a window the length of the send (longer
            # with retry backoff) in which an older correction could still fire and
            # land after the new command - the light would then obey the previous
            # intent, which reads as "I pressed the switch and it did the opposite".
            await self.async_cancel_verify_task(clear_expected=not verify)
            # No await from here to the send. Concurrent commands (HA's "all off"
            # on a multi-gang panel) interleave at the yield above, so the last one
            # past it must see every earlier merge and hold the newest epoch.
            if self._verify_task:
                # Scheduled by a concurrent command while we yielded; the epoch
                # bump below makes it stale, cancel it so it does not linger.
                self._verify_task.cancel()
                self._verify_task = None
            self._verify_epoch += 1
            if verify:
                # Keys an earlier command set that no echo has confirmed yet. On a
                # multi-gang panel every channel is its own command, so replacing the
                # expectation would drop verification for all channels but the last.
                unconfirmed = (self._expected_state or {}).get('params') or {}
                expected = {**unconfirmed, **expected_params}
                # Registered before sending: an echo that beats the ack can confirm it.
                self._expected_state = {'params': expected, 'timestamp': time.time()}
                command = control.begin(self.id, expected_params)
            else:
                control.settle(self.id)  # the expectations dropped above
        # This command owns verification until a newer one (or a confirming echo)
        # bumps the epoch.
        epoch = self._verify_epoch

        sent_at = time.monotonic()
        try:
            tracking = {'command': command} if command else {}
            result = await self.gateway.send(cmd, nodes=[node], **tracking)
        except BaseException:
            if command:
                control.finish(command, 'cancelled')
            # Cancelled or failed send: release the expectation registered above so
            # the next command does not merge (and later "correct") these keys.
            if self._verify_epoch == epoch and expected:
                self._expected_state = None
                control.settle(self.id)
            raise

        if command and not result:
            control.unanswered(command)
        if self._verify_epoch != epoch or not expected:
            if not self._expected_state:
                control.settle(self.id)  # nobody is going to verify it any more
            # Superseded or already confirmed while in flight: scheduling now would
            # let an older command's check resend it over the newer intent.
            return result
        if not result:
            self._expected_state = None
            control.settle(self.id)
            return result

        retry_node = {**node, 'set': expected}
        self._schedule_verify(
            self._verify_state_later(expected, cmd, retry_node, epoch=epoch, sent_at=sent_at),
            epoch,
        )
        _LOGGER.debug('[%s] Scheduled passive verification for %s', self.id, expected)
        return result


class GatewayDevice(XDevice):
    def __init__(self, gateway: "ProGateway"):
        super().__init__({
            'id': 0,
            'nt': NodeType.GATEWAY,
            'pid': 'gateway',
            'type': 'gateway',
        })
        self.id = gateway.host
        self.name = 'Yeelight Pro'
        self._gateway_ref = gateway
        # Re-setup converters after changing id
        self.setup_converters()

    def setup_converters(self):
        super().setup_converters()
        self.add_converter(Converter('connection', 'binary_sensor', device_class='connectivity'))
        self.add_converter(Converter('firmware', 'update'))
        self.add_converter(Converter('diagnostics', 'sensor'))

    @property
    def online(self):
        if self._gateway_ref:
            return self._gateway_ref.is_connected
        return None

    async def add_scene(self, node: dict):
        if not (nid := node.get('id')):
            return
        attr = f'scene_{nid}'
        if existing := self.converters.get(attr):
            if isinstance(existing, SceneConv):
                existing.node = node
            return
        self.add_converter(SceneConv(attr, 'button', node=node))
        await self.setup_entities()

    async def activate_scene(self, scene_id):
        """Trigger a scene through the gateway. Routed through the gateway's
        retry/stats machinery instead of bypassing it via raw `send`."""
        if not self.gateway or scene_id is None:
            return None
        return await self.gateway.send('gateway_set.prop', scenes=[{'id': scene_id}])


class LightDevice(XDevice):
    def _setup_light_converters(self):
        """Shared light converter setup used by LightDevice and GroupDevice."""
        self.add_converter(PropBoolConv('light', 'light', prop='p'))
        self.add_converter(DurationConv('delay', parent='light'))
        self.add_converter(DurationConv('delayoff', 'number', readable=False))
        self.add_converter(DurationConv('transition', prop='duration', parent='light'))
        if ColorMode.BRIGHTNESS in self.color_modes:
            self.add_converter(BrightnessConv('brightness', prop='l', parent='light'))
        if ColorMode.COLOR_TEMP in self.color_modes:
            self.add_converter(ColorTempKelvin('color_temp', prop='ct', parent='light'))
        if ColorMode.RGB in self.color_modes:
            self.add_converter(ColorRgbConv('rgb_color', prop='c', parent='light'))

    def setup_converters(self):
        super().setup_converters()
        self._setup_light_converters()
        if self.type == DeviceType.LIGHT_WITH_ZOOM_CT:
            self.add_converter(PropConv('angel', 'number'))

    @property
    def color_modes(self):
        modes = {
            ColorMode.ONOFF,
        }
        if self.type == DeviceType.LIGHT_WITH_BRIGHTNESS:
            modes.add(ColorMode.BRIGHTNESS)
        if self.type in (DeviceType.LIGHT_WITH_COLOR_TEMP, DeviceType.LIGHT_WITH_ZOOM_CT):
            modes.add(ColorMode.BRIGHTNESS)
            modes.add(ColorMode.COLOR_TEMP)
        if self.type == DeviceType.LIGHT_WITH_COLOR:
            modes.add(ColorMode.BRIGHTNESS)
            modes.add(ColorMode.COLOR_TEMP)
            modes.add(ColorMode.RGB)
        return modes


class ActionDevice(XDevice):
    def setup_converters(self):
        super().setup_converters()
        self.add_converter(Converter('action', 'sensor'))


class SwitchSensorDevice(ActionDevice):
    def setup_converters(self):
        super().setup_converters()
        self.add_converters(
            EventConv('panel.click'),
            EventConv('panel.hold'),
            EventConv('panel.release'),
        )


class RelayDevice(XDevice):
    def setup_converters(self):
        super().setup_converters()
        switches = self.switches
        if len(switches) == 1:
            self.add_converter(PropBoolConv('switch', 'switch', prop='1-p'))
        else:
            for i in self.switches:
                self.add_converter(PropBoolConv(f'switch{i}', 'switch', prop=f'{i}-p'))

    @property
    def switches(self):
        lst = {}
        for i in range(1, 9):
            if (p := self.switch_power(i)) is None:
                continue
            lst[i] = p
        return lst

    def switch_power(self, index=1):
        return self.prop_params.get(f'{index}-p')


class SwitchPanelDevice(RelayDevice, SwitchSensorDevice):
    def setup_converters(self):
        super().setup_converters()

        switches = self.switches
        if len(switches) == 1:
            self.add_converter(PropBoolConv('switch', 'switch', prop='1-sp'))
        else:
            for i in self.switches:
                self.add_converter(PropBoolConv(f'switch{i}', 'switch', prop=f'{i}-sp'))
        if '0-blp' in self.prop_params:
            self.add_converter(PropBoolConv('backlight', 'light', prop='0-blp'))

    def switch_power(self, index=1):
        return self.prop_params.get(f'{index}-sp')


class RelayDoubleDevice(XDevice):
    def setup_converters(self):
        super().setup_converters()
        self.add_converters(
            PropBoolConv('switch1', 'switch', prop='1-p'),
            PropBoolConv('switch2', 'switch', prop='2-p')
        )


class KnobDevice(SwitchSensorDevice):
    def setup_converters(self):
        super().setup_converters()
        self.add_converter(EventConv('knob.spin'))


class MotionDevice(XDevice):
    def setup_converters(self):
        super().setup_converters()
        self.add_converters(PropBoolConv('motion', 'binary_sensor', prop="mv", device_class='motion'))
        self.add_converter(EventConv('motion.true'))
        self.add_converter(EventConv('motion.false'))
        if self.type in [DeviceType.MOTION_WITH_LIGHT]:
            self.add_converter(PropConv('light', 'sensor', prop='level'))
        
        # This is a presence sensor with a built-in light sensor. Its type is still defined as 129,
        # so we can only temporarily distinguish it by the `cids` value.
        if 73 in (self.cids or []):
            # Regular presence sensors use cids = [9], while ceiling-mounted sensors with light detection use cids = [73].
            self.add_converter(PropConv(
                    attr='luminance',
                    domain='sensor',
                    prop='luminance',
                    unit_of_measurement='lx',
                    device_class='illuminance'
            ))

            # Currently, `approach.true` and `approach.false` seem to behave the same as `mv` (motion).


class ContactDevice(XDevice):
    def setup_converters(self):
        super().setup_converters()
        self.add_converter(Converter('contact', 'binary_sensor', device_class='door'))
        self.add_converter(EventConv('contact.open'))
        self.add_converter(EventConv('contact.close'))


class CoverDevice(XDevice):
    def setup_converters(self):
        super().setup_converters()
        self.add_converters(
            MotorConv('motor', 'cover'),
            PropConv('position', parent='motor', prop='tp'),
            PropConv('current_position', parent='motor', prop='cp'),
        )
        if 'rs' in self.prop_params:
            self.add_converter(PropBoolConv('reverse', 'switch', prop='rs'))


class WifiPanelDevice(RelayDoubleDevice):
    def __init__(self, node: dict):
        super().__init__({
            **node,
            'type': 'wifi_panel',
        })
        if not self.name:
            self.name = 'Yeelight Wifi Panel'

    async def set_prop(self, **kwargs):
        kwargs['method'] = 'device_set.prop'
        return await super().set_prop(**kwargs)

    def setup_converters(self):
        super().setup_converters()
        self.add_converter(Converter('action', 'sensor'))
        self.add_converter(EventConv('keyClick'))


class ClimateDevice(XDevice):
    def setup_converters(self):
        super().setup_converters()
        self.add_converter(Converter('climate', 'climate'))
        self.add_converter(PropBoolConv('is_on', parent='climate', prop='1-acp'))
        self.add_converter(PropConv('current_temperature', parent='climate', prop='1-acct'))
        self.add_converter(PropConv('target_temperature', parent='climate', prop='1-actt'))
        self.add_converter(PropMapConv('mode', parent='climate', prop='1-acm', map={
            1: HVACMode.COOL,
            2: HVACMode.DRY,
            4: HVACMode.FAN_ONLY,
            8: HVACMode.HEAT
        }))
        self.add_converter(PropMapConv('fan_mode', parent='climate', prop='1-acf', map={
            1: FAN_HIGH,
            2: FAN_MEDIUM,
            4: FAN_LOW
        }))
        
        # NYI
        # acd: Air conditioner delay switch remaining time (unit: milliseconds)
        # aco: Whether the air conditioner is online (air conditioner online status)


class GroupDevice(LightDevice):
    """Device representing a group of lights from the gateway."""

    # Fallback used until members are resolvable (gateway not yet attached, or
    # members not yet in the topology). Matches historical behavior: most groups
    # in this hardware are CT-capable so it's the safest broad default.
    _DEFAULT_COLOR_MODES = frozenset({
        ColorMode.ONOFF,
        ColorMode.BRIGHTNESS,
        ColorMode.COLOR_TEMP,
    })

    def __init__(self, node: dict):
        super().__init__(node)
        self.member_ids = node.get('cids') or []
        self.name = node.get('n') or f'Group {self.id}'

    def setup_converters(self):
        # Capabilities depend on members, resolved during the topology pass and
        # frozen once entities exist (HA can't change supported modes at runtime).
        # _finalize_groups is the single source of truth; skip rebuilds afterward
        # so a later prop_changed can't shrink a live group's converter set.
        if self.entities:
            return
        self.converters.clear()
        super().setup_converters()

    @property
    def color_modes(self):
        gateway = self.gateway
        if not gateway or not self.member_ids:
            return set(self._DEFAULT_COLOR_MODES)

        # Intersect member capabilities - a feature is only usable on the group
        # when every member supports it. If any member is unknown, fall back to
        # the default to avoid hiding controls users expect.
        member_modes: list[set] = []
        for mid in self.member_ids:
            member = gateway.devices.get(mid)
            if member is None:
                return set(self._DEFAULT_COLOR_MODES)
            modes = getattr(member, 'color_modes', None)
            if modes is None:
                return set(self._DEFAULT_COLOR_MODES)
            member_modes.append(set(modes))

        if not member_modes:
            return set(self._DEFAULT_COLOR_MODES)

        result = set.intersection(*member_modes)
        # ONOFF is always supported by lights - guarantee at least that.
        result.add(ColorMode.ONOFF)
        return result

    @property
    def online(self):
        return True
