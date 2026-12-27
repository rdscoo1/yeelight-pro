from __future__ import annotations

import asyncio
import itertools
import json
import logging
import random
import time
from collections import deque
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .const import DEFAULT_PORT, DEFAULT_TRANSITION_TIME, DOMAIN, PID_WIFI_PANEL
from .converters.base import Converter
from .device import GatewayDevice, WifiPanelDevice, XDevice
from .metrics import Command, ControlMetrics, request_kind

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)
# Raw gateway traffic, one line per message each way. A child logger, so it can
# be enabled on its own: custom_components.yeelight_pro.core.gateway.wire: debug
_WIRE_LOGGER = logging.getLogger(f'{__name__}.wire')
WIRE_LOG_MAX_BYTES = 2000  # topology dumps can be large
MSG_SPLIT = b'\r\n'

# Reconnect backoff settings
MIN_RECONNECT_DELAY = 1.0
MAX_RECONNECT_DELAY = 10.0  # LAN gateway: reconnect attempts are cheap, outages are not
RECONNECT_BACKOFF_FACTOR = 2.0

# Error thresholds
MAX_JSON_ERRORS = 5  # Reconnect after N consecutive JSON decode errors
KEEPALIVE_INTERVAL = 30  # Seconds between keepalive pings
KEEPALIVE_FAILURE_THRESHOLD = 2  # Reconnect after N consecutive failed keepalive pings

# Retry settings
DEFAULT_RETRIES = 3
RETRY_DELAY_BASE = 0.5  # Base delay between retries (exponential backoff)

READ_CHUNK_SIZE = 4096
READ_BUFFER_LIMIT = 1024 * 1024

@dataclass
class GatewayStatistics:
    """Gateway statistics for diagnostics."""
    start_time: float = field(default_factory=time.time)
    messages_sent: int = 0
    messages_received: int = 0
    commands_success: int = 0
    commands_failed: int = 0
    commands_retried: int = 0
    reconnect_count: int = 0
    keepalive_count: int = 0
    keepalive_success: int = 0
    keepalive_failed: int = 0
    state_mismatches: int = 0
    state_corrections: int = 0
    last_message_time: float = 0
    last_error: str | None = None
    last_error_time: float = 0
    # Exported by diagnostics only: too detailed for sensor attributes.
    control: ControlMetrics = field(default_factory=ControlMetrics)
    
    @property
    def uptime(self) -> float:
        """Return uptime in seconds."""
        return time.time() - self.start_time
    
    @property
    def success_rate(self) -> float:
        """Return command success rate as percentage."""
        total = self.commands_success + self.commands_failed
        return (self.commands_success / total * 100) if total > 0 else 100.0
    
    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary for diagnostics."""
        return {
            'uptime_seconds': round(self.uptime, 1),
            'messages_sent': self.messages_sent,
            'messages_received': self.messages_received,
            'commands_success': self.commands_success,
            'commands_failed': self.commands_failed,
            'commands_retried': self.commands_retried,
            'success_rate': round(self.success_rate, 1),
            'reconnect_count': self.reconnect_count,
            'keepalive_total': self.keepalive_count,
            'keepalive_success': self.keepalive_success,
            'keepalive_failed': self.keepalive_failed,
            'state_mismatches': self.state_mismatches,
            'state_corrections': self.state_corrections,
            'last_error': self.last_error,
            'last_error_time': self.last_error_time,
        }


class ProGateway:
    """Yeelight Pro Gateway TCP client."""
    
    host: str
    port: int = DEFAULT_PORT
    device: XDevice | None = None

    reader: asyncio.StreamReader | None = None
    writer: asyncio.StreamWriter | None = None
    main_task: asyncio.Task | None = None
    _keepalive_task: asyncio.Task | None = None
    _stopping: bool  # initialised in __init__; class-level annotation only

    def __init__(self, host: str, **options: Any) -> None:
        self.host = host
        self.port = int(options.get('port', DEFAULT_PORT))
        self.pid: int = options.get('pid', 1)
        self.hass: HomeAssistant | None = options.get('hass')
        self.config_entry = options.get('config_entry')
        self.timeout: float = options.get('timeout', 5)
        self.keepalive: float = options.get('keepalive', KEEPALIVE_INTERVAL)
        self.entry_id: str | None = options.get('entry_id')
        self.devices: dict[str | int, XDevice] = {}
        self.setups: dict[str, Callable] = {}
        self.log = options.get('logger', _LOGGER)
        self._msgs: dict[int | str, asyncio.Future] = {}
        # Monotonic correlation ids; random start avoids colliding with a
        # gateway that still remembers ids from a previous session.
        self._cid_counter = itertools.count(random.randint(1_000_000_000, 1_500_000_000))
        self._reconnect_delay: float = MIN_RECONNECT_DELAY
        self._stopping: bool = False
        self._json_error_count: int = 0
        # Consecutive requests that timed out with no inbound traffic at all.
        self._silent_timeouts: int = 0
        # Monotonic time the last counted silent timeout fired; requests sent before
        # it overlapped that window and must not count again.
        self._last_silent_at: float = 0.0
        self._last_rx_mono: float = 0.0
        self._last_topology_devices: set[str | int] = set()
        self._was_connected: bool = False
        # True once a reconnect attempt has failed. A bare link drop does not set
        # it: commands sent in a brief reconnect window wait for the link instead
        # of being silently skipped by HA as calls on unavailable entities.
        self.link_down: bool = False
        self._connect_lock = asyncio.Lock()
        self._send_lock = asyncio.Lock()
        self._background_tasks: set[asyncio.Task] = set()
        # Set while a connection is up. Senders wait on it; only run_forever connects.
        self._connected = asyncio.Event()
        # Set by a sender to cut run_forever's reconnect backoff short.
        self._wakeup = asyncio.Event()
        # node id -> token of the newest command that set state on it (see _send_with_retry).
        self._latest_set: dict[str | int, object] = {}
        # Recent read requests: their replies are read-backs even in *_post.prop shape.
        self._read_ids: deque[int | str] = deque(maxlen=64)
        # Requests nobody waits for any more; a reply to one is late.
        self._timed_out_ids: deque[int | str] = deque(maxlen=64)

        # Statistics for diagnostics
        self.stats = GatewayStatistics()

        # Light fade in seconds from the options flow. Exposed to lights as
        # XLightEntity.default_transition; not applied to commands yet.
        self.transition_time: float = float(options.get('transition_time', DEFAULT_TRANSITION_TIME))
        
        # Retry settings
        self._default_retries: int = options.get('retries', DEFAULT_RETRIES)

        self.log.debug('[%s] Gateway initialized, pid=%s', self.host, self.pid)

    def add_setup(self, domain: str, handler: Callable) -> None:
        """Add hass entity setup function."""
        if '.' in domain:
            _, domain = domain.rsplit('.', 1)
        self.setups[domain] = handler
        self.log.debug('[%s] Setup handler added: %s', self.host, domain)

    async def setup_entity(self, domain: str, device: XDevice, conv: Converter) -> None:
        """Setup a single entity for a device."""
        handler = self.setups.get(domain)
        if handler:
            handler(device, conv)
        else:
            self.log.warning('[%s] Setup handler not ready: domain=%s, device=%s', 
                           self.host, domain, device.id)

    async def add_device(self, device: XDevice, setup: bool = True) -> None:
        """Add a device to this gateway.

        When ``setup`` is False the device is registered but its entities are not
        created yet - used for groups, whose capabilities can only be derived
        after the full topology pass (see _finalize_groups).
        """
        if not device.hass:
            device.hass = self.hass
        if device.id not in self.devices:
            self.devices[device.id] = device
            self.log.debug('[%s] Device added: id=%s, name=%s, type=%s',
                          self.host, device.id, device.name, device.type)
        if self not in device.gateways:
            device.gateways.append(self)

        # Don't setup device from second gateway
        if len(device.gateways) > 1:
            return
        if setup:
            await device.setup_entities()

    async def _finalize_groups(self) -> None:
        """Re-derive group capabilities now that topology members are known.

        This finalizes each group within the topology message it appears in,
        assuming ``gateway_get.topology`` returns a COMPLETE snapshot (group and
        all its members in a single message). If members ever arrived in a later
        message, a group would finalize against the broad default and the
        ``if dvc.entities`` guard below would then freeze that stale set.
        """
        from .device import GroupDevice
        for dvc in list(self.devices.values()):
            if not isinstance(dvc, GroupDevice):
                continue
            if dvc.entities:
                # Entities already created on a previous topology pass - HA can't
                # change an entity's supported modes at runtime; keep them.
                continue
            dvc.setup_converters()
            await dvc.setup_entities()

    async def start(self) -> None:
        """Start the gateway connection."""
        if self.main_task and not self.main_task.done():
            self.log.debug('[%s] Gateway already running', self.host)
            return

        self._stopping = False
        self._reconnect_delay = MIN_RECONNECT_DELAY
        self._json_error_count = 0
        self.stats = GatewayStatistics()  # Reset statistics on start
        self._cancel_pending_messages()

        self.main_task = asyncio.create_task(self.run_forever())
        self.log.info('[%s] Gateway starting', self.host)
        await self.ready()

    async def ready(self) -> bool:
        """Wait up to `timeout` for the first connection. _connect requests topology."""
        if self.writer:
            return True
        try:
            await asyncio.wait_for(self._connected.wait(), self.timeout)
        except TimeoutError:
            self.log.warning('[%s] Gateway ready timeout', self.host)
            return False
        return True

    async def stop(self, *args: Any) -> None:
        """Stop the gateway connection and cleanup. Idempotent - safe to call multiple times."""
        if self._stopping:
            return
        self._stopping = True
        self.log.info('[%s] Gateway stopping', self.host)
        
        # Cancel keepalive task
        if self._keepalive_task and not self._keepalive_task.done():
            self._keepalive_task.cancel()
            try:
                await self._keepalive_task
            except asyncio.CancelledError:
                pass
        self._keepalive_task = None

        await self._cancel_background_tasks()

        for device in list(self.devices.values()):
            cancel_verify = getattr(device, "async_cancel_verify_task", None)
            if cancel_verify is not None:
                await cancel_verify()
        
        # Cancel all pending futures to avoid leaks
        self._cancel_pending_messages()
        self.stats.control.cancel_open()
        
        # Cancel main task
        if self.main_task and not self.main_task.done():
            self.main_task.cancel()
            try:
                await self.main_task
            except asyncio.CancelledError:
                pass
        self.main_task = None
        
        # Close connection
        await self._close_connection()
        
        # Remove gateway from devices
        for device in list(self.devices.values()):
            if self in device.gateways:
                device.gateways.remove(self)
        
        self.log.info('[%s] Gateway stopped', self.host)

    async def run_forever(self) -> None:
        """Main connection loop with exponential backoff."""
        while not self._stopping:
            try:
                if not await self.connect():
                    self._set_link_down(True)
                    delay = self._reconnect_delay
                    self.log.debug('[%s] Reconnect in %.1f seconds', self.host, delay)
                    await self._backoff_sleep(delay)
                    # Branch 1 backoff: failed to connect at all.
                    self._reconnect_delay = min(
                        self._reconnect_delay * RECONNECT_BACKOFF_FACTOR,
                        MAX_RECONNECT_DELAY
                    )
                    continue

                # Successful connect: reset backoff so the *first* post-disconnect
                # wait (Branch 2 below) always starts from MIN_RECONNECT_DELAY.
                self._reconnect_delay = MIN_RECONNECT_DELAY
                self._json_error_count = 0
                self._set_link_down(False)
                
                # Start keepalive task
                self._keepalive_task = asyncio.create_task(self._keepalive_loop())
                
                # Read messages in loop until disconnect
                await self._read_loop()
                
                # Cancel keepalive on disconnect
                if self._keepalive_task and not self._keepalive_task.done():
                    self._keepalive_task.cancel()
                    try:
                        await self._keepalive_task
                    except asyncio.CancelledError:
                        pass

                # Branch 2 backoff: was connected, then lost the connection.
                # _reconnect_delay was reset to MIN on successful connect above,
                # so the first wait here is always the minimum delay.
                if not self._stopping and not self.writer:
                    delay = self._reconnect_delay
                    self.log.debug(
                        '[%s] Reconnect in %.1f seconds after disconnect',
                        self.host,
                        delay,
                    )
                    await self._backoff_sleep(delay)
                    # Re-check after sleep: stop() may have been called during the wait.
                    # Without this guard, the backoff would advance even on clean shutdown.
                    if self._stopping:
                        break
                    self._reconnect_delay = min(
                        self._reconnect_delay * RECONNECT_BACKOFF_FACTOR,
                        MAX_RECONNECT_DELAY,
                    )
                
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self.log.error('[%s] Main loop error: %s', self.host, exc, exc_info=exc)
        self.log.debug('[%s] Main loop stopped', self.host)

    async def _backoff_sleep(self, delay: float) -> None:
        """Wait `delay` seconds before reconnecting, or less if a sender needs the link now."""
        try:
            await asyncio.wait_for(self._wakeup.wait(), delay)
        except TimeoutError:
            pass
        self._wakeup.clear()

    async def connect(self) -> bool:
        """Establish connection to gateway."""
        try:
            res = await asyncio.wait_for(self._connect(), self.timeout)
        except TimeoutError:
            self.log.error('[%s] Connection timeout', self.host)
            res = False
        except (ConnectionError, OSError) as exc:
            self.log.error('[%s] Connection error: %s', self.host, exc)
            res = False
        except Exception as exc:
            self.log.error('[%s] Unexpected connection error: %s', self.host, exc, exc_info=exc)
            res = False
        return res

    async def _connect(self) -> bool:
        """Internal connect implementation."""
        async with self._connect_lock:
            if self._writer_alive():
                return True

            self.log.debug('[%s] Connecting to port %d', self.host, self.port)
            self.reader, self.writer = await asyncio.open_connection(self.host, self.port)
            if not self.writer:
                return False

            self.log.info('[%s] Connected successfully', self.host)
            self._connected.set()
            self._wakeup.clear()  # a wake for this attempt must not skip the next backoff
            self._silent_timeouts = 0
            self._last_silent_at = 0.0

            self._update_connection_state(True)
            if self._was_connected:
                self.stats.reconnect_count += 1
                self._send_reconnect_notification()
            self._was_connected = True
            # Every connect needs topology: the first creates the devices (and can
            # come long after start() stopped waiting for it), later ones resync
            # state that changed while the link was down.
            self._track_background_task(self._create_task(self._reconcile_state()))
        return True

    async def check_available(self) -> Exception | None:
        """Check if gateway is reachable."""
        writer: asyncio.StreamWriter | None = None
        try:
            _, writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port),
                self.timeout,
            )
        except Exception as exc:  # noqa: BLE001
            self.log.error('[%s] Availability check failed: %s', self.host, exc)
            return exc
        finally:
            if writer:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:  # noqa: BLE001, S110
                    pass
        return None
    
    async def _keepalive_loop(self) -> None:
        """Send periodic keepalive pings to detect dead connections."""
        failures = 0
        method = 'device_get.node' if self.pid == PID_WIFI_PANEL else 'gateway_get.node'

        while not self._stopping and self.writer:
            try:
                await asyncio.sleep(self.keepalive)
                if self._stopping or not self.writer:
                    break
                # Send a lightweight node request as keepalive.
                result = await self._send_internal(method, params={'id': 0}, wait_result=True)
                self.stats.keepalive_count += 1
                if result is None:
                    failures += 1
                    self.stats.keepalive_failed += 1
                    self.log.warning(
                        '[%s] Keepalive failed (%d consecutive, %d/%d total)',
                        self.host,
                        failures,
                        self.stats.keepalive_failed,
                        self.stats.keepalive_count,
                    )
                    if failures >= KEEPALIVE_FAILURE_THRESHOLD:
                        await self._close_connection()
                        break
                    continue

                failures = 0
                self.stats.keepalive_success += 1
                # Log keepalive success only every 10th check to reduce noise
                if self.stats.keepalive_count % 10 == 0:
                    self.log.debug('[%s] Keepalive: %d/%d checks OK', 
                                  self.host, self.stats.keepalive_success, self.stats.keepalive_count)
            except asyncio.CancelledError:
                break
            except Exception as exc:  # noqa: BLE001
                self.log.debug('[%s] Keepalive error: %s', self.host, exc)
                await self._close_connection()
                break
    
    async def _reconcile_state(self) -> None:
        """Fetch topology after every (re)connect.

        The gateway answers with gateway_post.topology followed by a full
        gateway_post.prop dump, which refreshes every device's state.
        """
        self.log.info('[%s] Requesting topology after connect', self.host)
        try:
            await self.topology(wait_result=True)
            self.log.info('[%s] State reconciliation complete, %d devices', self.host, len(self.devices))
        except Exception as exc:  # noqa: BLE001
            self.log.warning('[%s] State reconciliation failed: %s', self.host, exc)
    
    async def _send_with_retry(
        self,
        method: str,
        retries: int = DEFAULT_RETRIES,
        *,
        command: Command | None = None,
        correction: bool = False,
        **kwargs: Any,
    ) -> dict | None:
        """Send command with retry logic."""
        control = self.stats.control
        written = False

        def on_write(at: float) -> None:
            nonlocal written
            control.wrote(command, at, retry=written, correction=correction)
            written = True

        if command or correction:
            kwargs['on_write'] = on_write
        last_error = None
        # Fire-and-forget: a None return from _send_internal is normal - don't
        # treat it as failure and don't retry.
        wait_result = kwargs.get('wait_result', True)
        # A retry must never land after a newer command for the same key on the same node:
        # ON (ack lost) -> OFF -> ON-retry leaves the light on against the user.
        token = object()

        def sets(n: Any) -> bool:
            return isinstance(n, dict) and 'id' in n and isinstance(n.get('set'), dict)

        targets = [(n['id'], k) for n in kwargs.get('nodes') or () if sets(n) for k in n['set']]
        for target in targets:
            self._latest_set[target] = token

        for attempt in range(retries):
            if attempt and targets:
                # Resend only the keys no newer command has taken over (copies, not the caller's dicts).
                nodes = []
                for n in kwargs['nodes']:
                    if sets(n):
                        kept = {k: v for k, v in n['set'].items()
                                if self._latest_set.get((n['id'], k)) is token}
                        if not kept:
                            continue
                        n = {**n, 'set': kept}
                    nodes.append(n)
                if not any(sets(n) for n in nodes):
                    self.log.debug('[%s] Dropping retry of %s: superseded by a newer command',
                                   self.host, method)
                    return None
                kwargs['nodes'] = nodes
            try:
                result = await self._send_internal(method, **kwargs)
                if result is not None:
                    self.stats.commands_success += 1
                    if command:
                        control.replied(command, result)
                    return result
                if not wait_result:
                    self.stats.commands_success += 1
                    return None

                # None result with wait_result=True indicates a real failure
                # (timeout, connection issue, etc.) - retry.
                if attempt < retries - 1:
                    self.stats.commands_retried += 1
                    delay = RETRY_DELAY_BASE * (2 ** attempt)
                    self.log.debug('[%s] Command %s returned None, retry %d/%d in %.1fs',
                                  self.host, method, attempt + 1, retries, delay)
                    await asyncio.sleep(delay)
            except (ConnectionError, BrokenPipeError, OSError) as exc:
                last_error = exc
                if attempt < retries - 1:
                    self.stats.commands_retried += 1
                    delay = RETRY_DELAY_BASE * (2 ** attempt)
                    self.log.debug('[%s] Command %s failed with %s, retry %d/%d in %.1fs', 
                                  self.host, method, type(exc).__name__, attempt + 1, retries, delay)
                    await asyncio.sleep(delay)
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                self.log.error('[%s] Command %s unexpected error: %s', self.host, method, exc)
                break
        
        # All retries failed
        self.stats.commands_failed += 1
        self.stats.last_error = str(last_error) if last_error else 'Command returned None'
        self.stats.last_error_time = time.time()
        self.log.warning('[%s] Command %s failed after %d attempts: %s', 
                        self.host, method, retries, last_error)
        return None

    async def _read_loop(self) -> None:
        """Read messages continuously until disconnect."""
        if not self.reader:
            return

        buffer = b""
        while not self._stopping:
            try:
                chunk = await self.reader.read(READ_CHUNK_SIZE)
                if not chunk:
                    if buffer:
                        self.log.debug(
                            '[%s] Dropping %d bytes of unfinished payload on disconnect',
                            self.host,
                            len(buffer),
                        )
                    self.log.warning('[%s] Connection closed by gateway', self.host)
                    break

                buffer += chunk
                if len(buffer) > READ_BUFFER_LIMIT:
                    self.log.warning(
                        '[%s] Read buffer exceeded limit (%d), forcing reconnect',
                        self.host,
                        READ_BUFFER_LIMIT,
                    )
                    break

                while MSG_SPLIT in buffer:
                    msg, buffer = buffer.split(MSG_SPLIT, 1)
                    if msg:
                        await self.on_message(msg)
            except asyncio.CancelledError:
                raise
            except (ConnectionError, BrokenPipeError, OSError) as exc:
                self.log.error('[%s] Read error: %s', self.host, exc)
                break
            except Exception as exc:
                self.log.error('[%s] Unexpected read error: %s', self.host, exc, exc_info=exc)
                break
        
        await self._close_connection()
    
    async def _close_connection(self) -> None:
        """Close the current connection."""
        async with self._connect_lock:
            writer = self.writer
            self.writer = None
            self.reader = None
            self._connected.clear()

        if writer:
            self.log.debug('[%s] Closing connection', self.host)
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:  # noqa: BLE001, S110
                pass
            self._update_connection_state(False)

        self._cancel_pending_messages()

    async def on_message(self, msg: bytes) -> None:
        """Handle incoming message from gateway."""
        _WIRE_LOGGER.debug('[%s] <- %s', self.host, msg[:WIRE_LOG_MAX_BYTES])
        try:
            dat = json.loads(msg.decode()) or {}
            # Reset error count on successful parse
            self._json_error_count = 0
            self._silent_timeouts = 0
            self._last_rx_mono = time.monotonic()
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            self._json_error_count += 1
            self.log.error('[%s] JSON decode error (%d/%d): %s; raw=%r', 
                          self.host, self._json_error_count, MAX_JSON_ERRORS, exc, msg[:200])
            if self._json_error_count >= MAX_JSON_ERRORS:
                self.log.error('[%s] Too many JSON errors, forcing reconnect', self.host)
                await self._close_connection()
            return

        cmd = dat.get("method")
        cid = cmd if cmd in ("gateway_post.topology", "device_post.topology") else dat.get("id")
        nodes = dat.get("nodes") or []
        is_topology = cmd in ("gateway_post.topology", "device_post.topology")

        self.stats.messages_received += 1
        self.stats.last_message_time = time.time()
        
        is_read_reply = cid in self._read_ids
        if cid in self._timed_out_ids:
            self._timed_out_ids.remove(cid)
            self.stats.control.late_replies_ignored += 1

        if cid is not None and self._resolve_waiter(cid, dat):
            pass
        elif cmd:
            self.log.debug('[%s] Message: method=%s, nodes=%d', self.host, cmd, len(nodes))

        if is_topology and not self.device:
            if self.pid == PID_WIFI_PANEL and nodes:
                self.device = WifiPanelDevice(nodes[0])
            else:
                self.device = GatewayDevice(self)
            self.log.debug('[%s] Gateway device created: type=%s', self.host, type(self.device).__name__)
            await self.add_device(self.device)

        if not nodes and "params" in dat:
            nodes = [dat["params"]]

        # Track devices in topology for stale device detection
        if is_topology:
            self.log.debug('[%s] Topology update: %d nodes', self.host, len(nodes))
            current_topology_devices: set[str | int] = set()
            for node in nodes:
                nid = node.get("id")
                if nid is not None:
                    current_topology_devices.add(nid)
            
            # Detect removed devices (P1.5)
            if self._last_topology_devices:
                removed = self._last_topology_devices - current_topology_devices
                for removed_id in removed:
                    if removed_id in self.devices and removed_id != self.device.id:
                        self.log.warning('[%s] Device disappeared from topology: %s', 
                                        self.host, removed_id)
                        # Mark device as unavailable (don't remove to preserve entity_id)
                        device = self.devices[removed_id]
                        device.prop['o'] = False  # Mark offline
                        device.update({'available': False})
            
            self._last_topology_devices = current_topology_devices

        for node in nodes:
            nid = node.get("id")
            if nid is None:
                continue
            try:
                await self._handle_node(cmd, is_topology, nid, node, is_read_reply)
            except Exception:
                # One malformed node must not take the link (and every other
                # device) down: the gateway would resend it after reconnecting.
                self.log.exception('[%s] Failed to handle node %s from %s', self.host, nid, cmd)

        if is_topology:
            await self._finalize_groups()

    async def _handle_node(
        self, cmd: str | None, is_topology: bool, nid: Any, node: dict, is_read_reply: bool = False
    ) -> None:
        """Apply one node of an incoming message to its device."""
        dvc = await XDevice.from_node(self, node) if is_topology else None
        if not dvc:
            dvc = self.device if nid == 0 else self.devices.get(nid)
        if not dvc:
            self.log.debug('[%s] Device not found for node: %s', self.host, nid)
            return

        if cmd in ("gateway_post.prop", "device_post.prop"):
            if is_read_reply:
                await dvc.prop_changed(node, source='gateway read-back')
            else:
                await dvc.prop_changed(node)
        elif cmd in ("gateway_post.event", "device_post.event"):
            await dvc.event_fired(node)

    async def send(
        self,
        method: str,
        wait_result: bool = True,
        *,
        command: Command | None = None,
        correction: bool = False,
        **kwargs: Any,
    ) -> dict | None:
        """Send a command to the gateway with retry.

        `command` and `correction` only feed the metrics. A state-changing request
        without either (a scene, a raw service call) is counted here as its own command.
        """
        # For topology and internal queries, send directly without retry
        if method in (
            "gateway_get.topology",
            "device_get.topology",
            "gateway_get.node",
            "device_get.node",
        ):
            return await self._send_internal(method, wait_result=wait_result, **kwargs)

        control = self.stats.control
        own = None
        if command is None and not correction and request_kind(method) == 'control':
            own = command = control.begin_raw(kwargs)
        try:
            result = await self._send_with_retry(
                method, self._default_retries, command=command, correction=correction,
                wait_result=wait_result, **kwargs,
            )
        except BaseException:
            if own:
                control.finish(own, 'cancelled')
            raise
        if own:
            if result is not None or (not wait_result and own.first_write_at is not None):
                control.finish(own, 'rejected' if own.error else 'accepted')
            else:
                control.unanswered(own)
        return result

    async def _send_internal(
        self,
        method: str,
        wait_result: bool = True,
        *,
        on_write: Callable[[float], None] | None = None,
        **kwargs: Any,
    ) -> dict | None:
        """Internal send implementation without queue or retry."""
        kind = request_kind(method, kwargs.get('params'))
        fut: asyncio.Future | None = None
        own_waiter = False
        should_send = True
        _close_after = False  # set inside lock, acted on after lock is released
        cid: str | int

        # Guard reserved wire-protocol keys. Caller bugs that pass `id` or
        # `method` via kwargs would otherwise silently overwrite cid/method
        # because of dict-merge precedence below.
        for reserved in ('id', 'method'):
            if reserved in kwargs:
                raise TypeError(
                    f"_send_internal got reserved kwarg {reserved!r}; "
                    f"pass via the appropriate parameter instead"
                )

        # Only run_forever opens connections: it is the one place that starts a
        # read loop, so a socket opened here would have nobody reading its replies
        # (the gateway would act on the command while we time out and resend it).
        if not self.writer and not await self._wait_connected():
            self.log.warning('[%s] Cannot send %s: not connected', self.host, method)
            return None

        async with self._send_lock:
            if not self.writer:
                # Connection died between the check above and acquiring the lock.
                self.log.warning('[%s] Cannot send %s: connection lost', self.host, method)
                return None

            if method in ("gateway_get.topology", "device_get.topology"):
                cid = method.replace("_get.", "_post.")
            else:
                # Mask to signed 32-bit range: the gateway firmware parses `id`
                # as an int32, so keep ids within the bound the original code used.
                cid = next(self._cid_counter) & 0x7FFF_FFFF

            if wait_result:
                existing = self._msgs.get(cid)
                if isinstance(cid, str) and existing and not existing.done():
                    fut = existing
                    should_send = False
                else:
                    fut = asyncio.get_running_loop().create_future()
                    self._msgs[cid] = fut
                    own_waiter = True

            sent_at = time.monotonic()
            if should_send:
                dat = {
                    'id': cid,
                    'method': method,
                    **kwargs,
                }
                self.log.debug('[%s] Send: %s id=%s', self.host, method, cid)
                raw = json.dumps(dat).encode()
                _WIRE_LOGGER.debug('[%s] -> %s', self.host, raw[:WIRE_LOG_MAX_BYTES])

                try:
                    self.writer.write(raw + MSG_SPLIT)
                    self.stats.control.writes[kind] += 1
                    if kind == 'read':
                        self._read_ids.append(cid)
                    if on_write:
                        on_write(sent_at)
                    await self.writer.drain()
                    self.stats.messages_sent += 1
                except Exception as exc:  # noqa: BLE001
                    self.log.error('[%s] Send error for %s: %s', self.host, method, exc)
                    self.stats.control.write_errors += 1
                    if own_waiter:
                        self._msgs.pop(cid, None)
                    if fut and not fut.done():
                        fut.cancel()
                    # Do NOT await _close_connection() here - it acquires _connect_lock
                    # which would be held under _send_lock, risking a lock-ordering issue.
                    _close_after = True
            else:
                self.log.debug(
                    '[%s] Join in-flight request: %s id=%s',
                    self.host,
                    method,
                    cid,
                )

        # _send_lock is released - safe to close the connection now.
        if _close_after:
            await self._close_connection()
            return None

        if not fut:
            return None

        try:
            result = await asyncio.wait_for(fut, self.timeout)
        except TimeoutError:
            self.log.debug('[%s] Timeout waiting for %s', self.host, method)
            self.stats.control.timeouts[kind] += 1
            if isinstance(cid, int):
                self._timed_out_ids.append(cid)
            if own_waiter and not fut.done():
                fut.cancel()
            if should_send and self._last_rx_mono < sent_at and sent_at > self._last_silent_at:
                # Nothing at all came back. A half-open link (gateway lost power or
                # Wi-Fi) still accepts writes, so without this every command burns
                # its whole retry budget until the keepalive notices, 35-70 s later.
                # Requests overlapping one silent window count once, so a burst of
                # commands during a short hiccup doesn't drop a healthy link.
                self._silent_timeouts += 1
                self._last_silent_at = time.monotonic()
                if self._silent_timeouts >= KEEPALIVE_FAILURE_THRESHOLD and self.writer:
                    self.log.warning('[%s] %d requests in a row got nothing back, reconnecting',
                                     self.host, self._silent_timeouts)
                    await self._close_connection()
            return None
        except asyncio.CancelledError:
            # Two different things land here. If _close_connection cancelled our
            # waiter, the reply is lost and the caller may retry. If the caller
            # itself is being cancelled, swallowing it makes _send_with_retry
            # resend a command nobody wants any more.
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise
            return None
        finally:
            if own_waiter:
                self._msgs.pop(cid, None)

        return result

    async def _wait_connected(self) -> bool:
        """Wake run_forever out of its backoff and wait up to `timeout` for a connection."""
        if self._stopping or not self.main_task or self.main_task.done():
            return False
        # A send from inside the read loop (on_message) runs in main_task, the only
        # task that can reconnect: waiting here would just block it for `timeout`.
        if asyncio.current_task() is self.main_task:
            return False
        self._wakeup.set()
        try:
            await asyncio.wait_for(self._connected.wait(), self.timeout)
        except TimeoutError:
            return False
        return self.writer is not None

    async def topology(self, wait_result: bool = False) -> dict | None:
        """Request topology from gateway."""
        cmd = 'device_get.topology' if self.pid == PID_WIFI_PANEL else 'gateway_get.topology'
        return await self._send_internal(cmd, wait_result=wait_result)

    async def get_node(self, nid: int = 0, wait_result: bool = True) -> dict | None:
        """Get node information."""
        cmd = 'device_get.node' if self.pid == PID_WIFI_PANEL else 'gateway_get.node'
        return await self.send(cmd, params={'id': nid}, wait_result=wait_result)

    @property
    def is_connected(self) -> bool:
        """Return True if gateway is connected."""
        return self.writer is not None and not self._stopping
    
    @property
    def device_count(self) -> int:
        """Return number of devices."""
        return len(self.devices)
    
    @property
    def stopping(self) -> bool:
        """Return True if gateway is in the process of stopping."""
        return self._stopping

    @property
    def reconnect_delay(self) -> float:
        """Return current reconnect backoff delay."""
        return self._reconnect_delay

    @property
    def default_retries(self) -> int:
        """Return how many times a command is sent before giving up on an ACK."""
        return self._default_retries

    @property
    def json_error_count(self) -> int:
        """Return consecutive JSON decode error count."""
        return self._json_error_count

    @property
    def pending_message_count(self) -> int:
        """Return number of pending command futures."""
        return len(self._msgs)

    @property
    def last_topology_device_ids(self) -> set:
        """Return device IDs from the last topology response."""
        return set(self._last_topology_devices)

    @property
    def diagnostics(self) -> dict[str, Any]:
        """Return diagnostics data."""
        return {
            'host': self.host,
            'connected': self.is_connected,
            'device_count': self.device_count,
            'pid': self.pid,
            'transition_time': self.transition_time,
            **self.stats.to_dict(),
        }

    def _update_connection_state(self, connected: bool) -> None:
        """Update the gateway device."""
        if self.device:
            self.device.update({'connection': connected, 'available': connected})

    def _set_link_down(self, down: bool) -> None:
        """Set link_down and re-publish every device entity on a change.

        Device entities derive `available` from link_down, so a state write is
        all they need to pick up the change.
        """
        if self.link_down == down:
            return
        self.link_down = down
        for dvc in self.devices.values():
            if dvc is self.device:
                continue
            for entity in dvc.entities.values():
                if entity.added:
                    entity.async_write_ha_state()

    def _send_reconnect_notification(self) -> None:
        """Send persistent notification on reconnect."""
        if not self.hass:
            return
        try:
            from homeassistant.components import persistent_notification
            persistent_notification.async_create(
                self.hass,
                f"Gateway {self.host} reconnected at {time.strftime('%H:%M:%S')} "
                f"(reconnect #{self.stats.reconnect_count} since start)",
                title="Yeelight Pro Reconnected",
                # One per gateway: re-creating it re-shows it after a dismiss, so
                # repeated reconnects stay visible without piling up.
                notification_id=f"{DOMAIN}-reconnect-{self.host}",
            )
        except Exception as exc:  # noqa: BLE001
            self.log.debug('[%s] Failed to send reconnect notification: %s', self.host, exc)

    def _create_task(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task:
        """Create a background task bound to HA loop when available."""
        if self.hass:
            return self.hass.async_create_task(coro)
        return asyncio.create_task(coro)

    def _track_background_task(self, task: asyncio.Task) -> None:
        """Track a background task to guarantee cleanup on stop()."""
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _cancel_background_tasks(self) -> None:
        """Cancel tracked background tasks."""
        if not self._background_tasks:
            return

        tasks = list(self._background_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._background_tasks.clear()

    def _writer_alive(self) -> bool:
        """Return True if writer is open and usable."""
        if not self.writer:
            return False
        is_closing = getattr(self.writer, "is_closing", None)
        if callable(is_closing):
            return not is_closing()
        return True

    def _cancel_pending_messages(self) -> None:
        """Cancel every pending command future."""
        for cid, fut in list(self._msgs.items()):
            if not fut.done():
                fut.cancel()
            self._msgs.pop(cid, None)

    def _resolve_waiter(self, cid: str | int, data: dict[str, Any]) -> bool:
        """Resolve pending waiter if it exists and is still active.

        Always pops the entry from _msgs so callers do not need to clean up,
        including the join-in-flight path where own_waiter is False.
        """
        fut = self._msgs.pop(cid, None)
        if not fut:
            return False
        if fut.done():
            return False
        fut.set_result(data)
        return True
