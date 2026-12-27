"""Device registry links, against the real registry and entity platforms."""

import json
import logging

import pytest
from homeassistant.const import CONF_HOST
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import label_registry as lr
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.yeelight_pro.core.const import (
    CONF_GATEWAYS,
    CONF_PID,
    DOMAIN,
    PID_WIFI_PANEL,
)
from custom_components.yeelight_pro.core.device import (
    DeviceType,
    GatewayDevice,
    NodeType,
)
from custom_components.yeelight_pro.core.gateway import ProGateway

GATEWAY_NODE = {"id": 0, "nt": NodeType.GATEWAY}
LAMP = {
    "id": 100,
    "nt": NodeType.MESH,
    "type": DeviceType.LIGHT_WITH_BRIGHTNESS,
    "n": "Lamp",
    "prop": {"o": True, "params": {"p": True, "l": 80}},
}
GROUP = {"id": 200, "nt": NodeType.GROUP, "n": "Group", "cids": [100]}


@pytest.fixture(autouse=True)
def offline_gateway(monkeypatch):
    """Nothing connects: tests feed messages straight to on_message."""

    async def no_connection(self):
        self._stopping = False

    monkeypatch.setattr(ProGateway, "start", no_connection)


@pytest.fixture
async def setup_entry(hass):
    """Set up config entries and unload whatever is still loaded afterwards."""
    entries = []

    async def _setup(host="gw-a", **data):
        entry = MockConfigEntry(
            domain=DOMAIN, unique_id=host, title=host, data={CONF_HOST: host, **data}
        )
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        entries.append(entry)
        return entry

    yield _setup
    for entry in entries:
        await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def topology(hass, entry, *nodes):
    gateway = hass.data[DOMAIN][CONF_GATEWAYS][entry.entry_id]
    await gateway.on_message(
        json.dumps({"method": "gateway_post.topology", "nodes": nodes}).encode()
    )
    await hass.async_block_till_done()
    return gateway


def find(hass, entry, uid):
    """Return the entry's device; version-neutral, no deprecated lookups."""
    found = [
        device
        for device in dr.async_entries_for_config_entry(
            dr.async_get(hass), entry.entry_id
        )
        if (DOMAIN, uid) in device.identifiers
    ]
    assert len(found) <= 1
    return found[0] if found else None


def assert_no_registry_warnings(caplog):
    bad = [
        r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.WARNING
        and r.name != "asyncio"  # slow-callback notes
        and any(
            s in r.getMessage()
            for s in ("via_device", "device_registry", "device info")
        )
    ]
    assert bad == []


async def test_first_setup_links_children_to_the_gateway_without_warnings(
    hass, setup_entry, caplog
):
    entry = await setup_entry()
    await topology(hass, entry, GATEWAY_NODE, LAMP, GROUP)

    parent = find(hass, entry, "gw-a-gw-a")
    assert parent.via_device_id is None
    assert find(hass, entry, "gw-a-100").via_device_id == parent.id
    assert find(hass, entry, "gw-a-200").via_device_id == parent.id
    assert_no_registry_warnings(caplog)


async def test_child_added_before_any_gateway_entity_is_linked(
    hass, setup_entry, caplog
):
    entry = await setup_entry()
    gateway = hass.data[DOMAIN][CONF_GATEWAYS][entry.entry_id]
    # Known to the gateway client, but none of its entities reached the registry.
    gateway.device = GatewayDevice(gateway)
    await topology(hass, entry, LAMP)

    parent = find(hass, entry, "gw-a-gw-a")
    assert parent is not None
    assert find(hass, entry, "gw-a-100").via_device_id == parent.id

    # The gateway's own entities then attach to that same device.
    await gateway.add_device(gateway.device)
    await hass.async_block_till_done()
    assert find(hass, entry, "gw-a-gw-a").id == parent.id
    assert er.async_entries_for_device(er.async_get(hass), parent.id)
    assert_no_registry_warnings(caplog)


async def test_reload_keeps_ids_links_and_user_edits(hass, setup_entry, caplog):
    entry = await setup_entry()
    await topology(hass, entry, GATEWAY_NODE, LAMP)
    registry = dr.async_get(hass)
    before = find(hass, entry, "gw-a-100")
    label = lr.async_get(hass).async_create("Upstairs").label_id
    registry.async_update_device(before.id, name_by_user="Mine", labels={label})
    orphan = registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "gw-a-999")}, name="Old"
    )
    entities = {e.entity_id: e.unique_id for e in er.async_get(hass).entities.values()}

    for _ in range(2):
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        # Not reported yet after the restart: the stored link must survive.
        assert find(hass, entry, "gw-a-100").via_device_id == before.via_device_id
        await topology(hass, entry, GATEWAY_NODE, LAMP)

    after = find(hass, entry, "gw-a-100")
    assert (after.id, after.via_device_id) == (before.id, before.via_device_id)
    assert after.name_by_user == "Mine"
    assert after.labels == {label}
    assert registry.async_get(orphan.id) is not None
    assert {
        e.entity_id: e.unique_id for e in er.async_get(hass).entities.values()
    } == entities
    assert_no_registry_warnings(caplog)


async def test_unknown_parent_does_not_clear_an_existing_link(
    hass, setup_entry, monkeypatch
):
    entry = await setup_entry()
    await topology(hass, entry, GATEWAY_NODE, LAMP)
    linked = find(hass, entry, "gw-a-100").via_device_id
    assert linked

    assert await hass.config_entries.async_reload(entry.entry_id)
    monkeypatch.setattr("custom_components.yeelight_pro._find_device", lambda *_: None)
    await topology(hass, entry, GATEWAY_NODE, LAMP)

    assert find(hass, entry, "gw-a-100").via_device_id == linked


async def test_two_gateways_with_the_same_local_ids_stay_separate(
    hass, setup_entry, caplog
):
    first = await setup_entry("gw-a")
    second = await setup_entry("gw-b")
    await topology(hass, second, GATEWAY_NODE, LAMP, GROUP)
    await topology(hass, first, GATEWAY_NODE, LAMP, GROUP)

    parents = {}
    for entry, name in ((first, "gw-a"), (second, "gw-b")):
        parents[name] = find(hass, entry, f"{name}-{name}")
        for uid in ("100", "200"):
            assert find(hass, entry, f"{name}-{uid}").via_device_id == parents[name].id
    assert parents["gw-a"].id != parents["gw-b"].id
    assert_no_registry_warnings(caplog)


async def test_legacy_unique_id_and_device_are_kept(hass, setup_entry, caplog):
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id="gw-a", title="gw-a", data={CONF_HOST: "gw-a"}
    )
    entry.add_to_hass(hass)
    old_device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "100"), (DOMAIN, "gw-a-100")},
    )
    old_entity = er.async_get(hass).async_get_or_create(
        "light",
        DOMAIN,
        "100-light",
        config_entry=entry,
        device_id=old_device.id,
        suggested_object_id="history",
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await topology(hass, entry, GATEWAY_NODE, LAMP)

    kept = er.async_get(hass).async_get(old_entity.entity_id)
    assert (kept.unique_id, kept.device_id) == ("100-light", old_device.id)
    device = dr.async_get(hass).async_get(old_device.id)
    assert device.identifiers == {(DOMAIN, "100"), (DOMAIN, "gw-a-100")}
    assert device.via_device_id == find(hass, entry, "gw-a-gw-a").id
    assert_no_registry_warnings(caplog)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_wifi_panel_is_the_parent_and_never_links_to_itself(
    hass, setup_entry, caplog
):
    entry = await setup_entry(**{CONF_PID: PID_WIFI_PANEL})
    panel = {
        "id": 500,
        "nt": NodeType.MESH,
        "type": DeviceType.RELAY_DOUBLE,
        "n": "Panel",
        "prop": {"o": True, "params": {"1-p": True, "2-p": False}},
    }
    await topology(hass, entry, panel, LAMP)

    parent = find(hass, entry, "gw-a-500")
    assert parent.via_device_id is None
    assert find(hass, entry, "gw-a-100").via_device_id == parent.id
    assert_no_registry_warnings(caplog)


async def remove_stale(hass, **data):
    return await hass.services.async_call(
        DOMAIN, "remove_stale_devices", data, blocking=True
    )


@pytest.fixture
def removal_results(monkeypatch):
    """Collect what the service reports to the user."""
    messages = []
    monkeypatch.setattr(
        "custom_components.yeelight_pro.persistent_notification.async_create",
        lambda _hass, message, **_: messages.append(message),
    )
    return messages


async def test_stale_device_with_two_identifiers_is_removed_once(
    hass, setup_entry, removal_results
):
    entry = await setup_entry()
    await topology(hass, entry, GATEWAY_NODE, LAMP)
    registry = dr.async_get(hass)
    stale = [
        registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, str(uid)), (DOMAIN, f"gw-a-{uid}")},
            name=f"Old {uid}",
        ).id
        for uid in (998, 999)
    ]

    await remove_stale(hass, dry_run=True)
    assert all(registry.async_get(device_id) for device_id in stale)
    await remove_stale(hass)

    assert not any(registry.async_get(device_id) for device_id in stale)
    assert find(hass, entry, "gw-a-100") and find(hass, entry, "gw-a-gw-a")
    for message, verb in zip(removal_results, ("Would remove", "Removed"), strict=True):
        assert message.startswith(f"{verb} 2 stale device(s)")
        assert message.count("(ID: 998)") == message.count("(ID: 999)") == 1


async def test_device_with_one_current_identifier_is_not_stale(
    hass, setup_entry, removal_results
):
    """An identifier left from a former gateway address must not doom a live device."""
    entry = await setup_entry()
    await topology(hass, entry, GATEWAY_NODE, LAMP)
    lamp = find(hass, entry, "gw-a-100")
    dr.async_get(hass).async_update_device(
        lamp.id, new_identifiers={(DOMAIN, "former-host-100"), (DOMAIN, "gw-a-100")}
    )

    await remove_stale(hass)

    assert dr.async_get(hass).async_get(lamp.id) is not None
    assert removal_results == ["Removed 0 stale device(s)"]
