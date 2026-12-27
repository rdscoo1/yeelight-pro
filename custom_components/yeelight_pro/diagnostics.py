"""Diagnostics support for Yeelight Pro."""
from __future__ import annotations

import re
from typing import Any

from homeassistant.components.diagnostics import REDACTED, async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant
from homeassistant.loader import async_get_integration
from homeassistant.util import dt as dt_util

from .core.const import CONF_GATEWAYS, DOMAIN
from .core.device import STATE_VERIFY_GRACE, STATE_VERIFY_RETRIES, STATE_VERIFY_TIMEOUT
from .core.gateway import ProGateway
from .core.metrics import MODE, SCHEMA_VERSION, anonymous_label

TO_REDACT = {
    CONF_HOST,
    "host",
    "title",  # the config flow names the entry after its host
}
_IPV4 = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")


def _scrub(value: Any, hosts: set[str]) -> Any:
    """Remove host addresses from inside values; async_redact_data only looks at keys."""
    if isinstance(value, dict):
        return {key: _scrub(item, hosts) for key, item in value.items()}
    if isinstance(value, list):
        return [_scrub(item, hosts) for item in value]
    if isinstance(value, str):
        for host in hosts:
            value = value.replace(host, REDACTED)
    return value


def _metrics(gtw: ProGateway, entry_id: str, version: str) -> dict[str, Any]:
    """Return the anonymous metrics block. Its format is described in docs/METRICS.md."""
    control = gtw.stats.control
    return {
        "schema_version": SCHEMA_VERSION,
        "integration_version": version,
        "mode": MODE,
        "policy": {
            "ack_timeout_seconds": gtw.timeout,
            "send_attempts": gtw.default_retries,
            "verify_timeout_seconds": STATE_VERIFY_TIMEOUT,
            "verify_corrections": STATE_VERIFY_RETRIES,
            "verify_grace_seconds": STATE_VERIFY_GRACE,
        },
        "gateway": anonymous_label(entry_id, "gateway"),
        "gateway_type": gtw.pid,
        "snapshot_at": dt_util.utcnow().isoformat(),
        "period_id": control.period_id,
        "uptime_seconds": round(control.uptime, 1),
        "reconnects": gtw.stats.reconnect_count,
        **control.snapshot(lambda device: anonymous_label(entry_id, device)),
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    gtw: ProGateway | None = hass.data.get(DOMAIN, {}).get(CONF_GATEWAYS, {}).get(entry.entry_id)
    
    diagnostics_data: dict[str, Any] = {
        "entry": {
            "entry_id": entry.entry_id,
            "version": entry.version,
            "domain": entry.domain,
            "title": entry.title,
            "data": dict(entry.data),
            "options": dict(entry.options),
        },
        "gateway": None,
        "metrics": None,
    }
    
    if gtw:
        devices_info = []
        for dev_id, device in gtw.devices.items():
            devices_info.append({
                "id": dev_id,
                "name": device.name,
                "type": device.type,
                "pid": device.pid,
                "nt": device.nt,
                "online": device.online,
                "firmware_version": device.firmware_version,
                "converters": list(device.converters.keys()),
                "entities": list(device.entities.keys()),
            })
        
        statistics = gtw.stats.to_dict()
        if statistics["last_error"]:
            # A connection error quotes the resolved address, even for a host name.
            statistics["last_error"] = _IPV4.sub(REDACTED, statistics["last_error"])

        diagnostics_data["gateway"] = {
            "host": gtw.host,
            "port": gtw.port,
            "pid": gtw.pid,
            "connected": gtw.is_connected,
            "stopping": gtw.stopping,
            "reconnect_delay": gtw.reconnect_delay,
            "json_error_count": gtw.json_error_count,
            "keepalive_interval": gtw.keepalive,
            "pending_messages": gtw.pending_message_count,
            "devices_count": gtw.device_count,
            "last_topology_devices": list(gtw.last_topology_device_ids),
            "setups_registered": list(gtw.setups.keys()),
            "statistics": statistics,
            "devices": devices_info,
            # For the owner to match metrics rows with devices; not part of `metrics`.
            "device_labels": {
                anonymous_label(entry.entry_id, dev_id): dev_id
                for dev_id, device in gtw.devices.items() if device is not gtw.device
            },
        }
        version = (await async_get_integration(hass, DOMAIN)).version
        diagnostics_data["metrics"] = _metrics(gtw, entry.entry_id, str(version))

    hosts = {
        host for host in (
            entry.data.get(CONF_HOST), entry.options.get(CONF_HOST), entry.unique_id,
            gtw and gtw.host,
        ) if host
    }
    return async_redact_data(_scrub(diagnostics_data, hosts), TO_REDACT)
