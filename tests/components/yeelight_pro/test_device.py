import asyncio
import sys
import time

import pytest
from homeassistant.components.climate import FAN_HIGH, FAN_LOW, FAN_MEDIUM
from homeassistant.components.climate.const import HVACMode
from homeassistant.components.light import ColorMode

from custom_components.yeelight_pro.core.converters.base import (
    Converter,
    EventConv,
    PropBoolConv,
    PropConv,
    PropMapConv,
    SceneConv,
)
from custom_components.yeelight_pro.core.device import (
    STATE_VERIFY_RETRIES,
    ClimateDevice,
    ContactDevice,
    CoverDevice,
    DeviceType,
    GatewayDevice,
    LightDevice,
    MotionDevice,
    NodeType,
    RelayDevice,
    RelayDoubleDevice,
    SwitchPanelDevice,
    WifiPanelDevice,
    XDevice,
)


class FakeGateway:
    """Минимальная заглушка ProGateway для тестов XDevice.from_node и set_prop."""

    def __init__(self, host="1.2.3.4", pid=1):
        self.host = host
        self.pid = pid
        self.devices = {}
        self.sent = []
        self.get_node_calls = []
        self.add_device_calls = []
        self.setup_entity_calls = []
        # device для случая GatewayDevice (в реальном коде это сам gateway-девайс)
        self.device = None

    async def get_node(self, node_id, wait_result=False):
        self.get_node_calls.append((node_id, wait_result))
        return {"id": node_id}

    async def add_device(self, dvc, setup: bool = True):
        self.devices[dvc.id] = dvc
        self.add_device_calls.append(dvc)

    async def setup_entity(self, domain, device, conv):
        self.setup_entity_calls.append((domain, device, conv))

    async def send(self, method, params=None, wait_result=True, **kwargs):
        self.sent.append((method, params, wait_result, kwargs))
        return {"ok": True}


# asyncio.Task(eager_start=...) landed in Python 3.12; Home Assistant's own
# create_eager_task relies on it. On 3.11 the fake falls back to lazy scheduling,
# so the eager-start regressions below still run, they just do not exercise the
# eager path there.
SUPPORTS_EAGER_TASKS = sys.version_info >= (3, 12)


class FakeHass:
    """Простейший hass с async_create_task.

    Использует eager_start=True, как настоящий HomeAssistant.async_create_task
    (по умолчанию с 2024.5). Это важно: при eager-старте корутина выполняется
    синхронно до первого await ещё ДО того, как вызывающий код присвоит
    результат в self._verify_task, поэтому задача не может опознать себя
    через asyncio.current_task(). Ленивый loop.create_task такой класс багов
    маскирует.
    """

    def __init__(self, loop=None):
        self.loop = loop or asyncio.get_event_loop()
        self.created_tasks = []

    def async_create_task(self, coro):
        if SUPPORTS_EAGER_TASKS:
            task = asyncio.Task(coro, loop=self.loop, eager_start=True)
        else:
            task = self.loop.create_task(coro)
        self.created_tasks.append(task)
        return task


def make_xdevice():
    node = {"id": 1, "nt": NodeType.MESH, "type": 0, "n": "Test"}
    dev = XDevice(node)
    dev.hass = FakeHass()
    return dev


# ---------- from_node ----------


@pytest.mark.asyncio
async def test_from_node_invalid_nt_returns_none():
    gw = FakeGateway()
    node = {"id": 1, "nt": 999, "type": DeviceType.LIGHT}
    dvc = await XDevice.from_node(gw, node)
    assert dvc is None


@pytest.mark.asyncio
async def test_from_node_light_creates_lightdevice_and_registers_on_gateway():
    gw = FakeGateway(pid=1)
    node = {
        "id": 10,
        "nt": NodeType.MESH,
        "type": DeviceType.LIGHT,
        "n": "Lamp",
    }

    dvc = await XDevice.from_node(gw, node)

    assert isinstance(dvc, LightDevice)
    assert dvc.id == 10
    assert dvc.name == "Lamp"
    # add_device был вызван
    assert 10 in gw.devices


@pytest.mark.asyncio
async def test_from_node_reuses_existing_device_and_updates_name():
    gw = FakeGateway()
    node_old = {"id": 1, "nt": NodeType.MESH, "type": DeviceType.LIGHT, "n": "Old"}
    existing = LightDevice(node_old)
    gw.devices[1] = existing

    node_new = {"id": 1, "nt": NodeType.MESH, "type": DeviceType.LIGHT, "n": "New"}

    dvc = await XDevice.from_node(gw, node_new)

    assert dvc is existing
    assert existing.name == "New"
    # add_device не должен был вызываться ещё раз
    assert gw.add_device_calls == []


@pytest.mark.asyncio
async def test_from_node_ignores_unsupported_node_types():
    gw = FakeGateway()

    light = await XDevice.from_node(gw, {"id": 1, "nt": NodeType.MESH, "type": DeviceType.LIGHT})
    # невалидный nt -> узел игнорируется
    ignored = await XDevice.from_node(gw, {"id": 2, "nt": 0, "type": DeviceType.LIGHT})

    assert isinstance(light, LightDevice)
    assert light.id == 1
    assert ignored is None
    assert 2 not in gw.devices


# ---------- subscribe_attrs / decode / encode / update ----------


def test_subscribe_attrs_collects_self_and_children_converters():
    dev = make_xdevice()

    main = Converter("main")

    child = Converter("child1", parent="main")
    other = Converter("other", parent="other_parent")

    dev.add_converters(main, child, other)

    attrs = dev.subscribe_attrs(main)
    assert attrs == {"main", "child1"}


def test_decode_uses_prop_and_params_for_propconv():
    dev = make_xdevice()

    c1 = Converter("a")
    c2 = PropConv("b", prop="bx")

    dev.add_converters(c1, c2)

    value = {
        "a": 1,
        "params": {"bx": 2, "ignore": 9},
    }

    payload = dev.decode(value)
    assert payload == {"a": 1, "b": 2}


def test_decode_event_uses_event_name_for_lookup():
    dev = make_xdevice()

    # motion.true
    conv_motion = EventConv("motion.true")
    dev.converters["motion.true"] = conv_motion

    data = {"value": "motion.true", "params": {"foo": "bar"}}
    payload = dev.decode_event(data)
    # EventConv превращает motion.true -> motion: True + params
    assert payload["motion"] is True
    assert payload["foo"] == "bar"

    # panel.click
    conv_panel = EventConv("panel.click")
    dev.converters["panel.click"] = conv_panel
    data2 = {"value": "panel.click", "params": {"key": 1, "count": 2}}
    payload2 = dev.decode_event(data2)
    assert payload2["event"] == "panel.click"
    assert payload2["action"] == "button1_double"
    assert payload2["button"] == 1


def test_encode_builds_set_section_for_propconv():
    dev = make_xdevice()

    c1 = Converter("plain")
    c2 = PropConv("in_params", prop="p1")
    dev.add_converters(c1, c2)

    payload = dev.encode({"plain": 10, "in_params": 20})
    assert payload["plain"] == 10
    assert payload["set"]["p1"] == 20


def test_update_pushes_state_to_interested_entities_only():
    dev = make_xdevice()

    class FakeEntity:
        def __init__(self, subscribed_attrs, added):
            self.subscribed_attrs = set(subscribed_attrs)
            self.added = added
            self.state_calls = []
            self.write_calls = 0

        def async_set_state(self, value):
            self.state_calls.append(value)

        def async_write_ha_state(self):
            self.write_calls += 1

    e1 = FakeEntity({"a"}, added=True)
    e2 = FakeEntity({"b"}, added=False)

    dev.entities["e1"] = e1
    dev.entities["e2"] = e2

    dev.update({"a": 1, "b": 2})

    assert e1.state_calls == [{"a": 1, "b": 2}]
    assert e1.write_calls == 1

    assert e2.state_calls == [{"a": 1, "b": 2}]
    assert e2.write_calls == 0


@pytest.mark.asyncio
async def test_get_node_calls_gateway_send():
    dev = make_xdevice()
    gw = FakeGateway()
    dev.gateways.append(gw)

    res = await dev.get_node()

    # возвращаемое значение — то, что вернул gateway.send
    assert res == {"ok": True}

    # send() был вызван с правильным методом и params
    assert len(gw.sent) == 1
    method, params, wait_result, _kwargs = gw.sent[0]
    assert method == "gateway_get.node"
    assert params == {"id": dev.id}
    assert wait_result is True


@pytest.mark.asyncio
async def test_set_prop_builds_payload_and_calls_gateway():
    dev = make_xdevice()
    gw = FakeGateway()
    dev.gateways.append(gw)

    await dev.set_prop(foo="bar")

    assert len(gw.sent) == 1
    method, params, _wait_result, kwargs = gw.sent[0]
    assert method == "gateway_set.prop"
    assert params is None  # мы передаём nodes через kwargs
    assert "nodes" in kwargs
    node = kwargs["nodes"][0]
    assert node["id"] == dev.id
    assert node["nt"] == dev.nt
    assert node["foo"] == "bar"


# ---------- LightDevice / MotionDevice / CoverDevice / WifiPanelDevice / ClimateDevice ----------


def test_lightdevice_color_modes_by_type_and_converters():
    # базовый светильник
    d0 = LightDevice({"id": 1, "nt": NodeType.MESH, "type": DeviceType.LIGHT})
    assert d0.color_modes == {ColorMode.ONOFF}
    assert "light" in d0.converters
    assert isinstance(d0.converters["light"], PropBoolConv)

    # с яркостью
    d1 = LightDevice({"id": 2, "nt": NodeType.MESH, "type": DeviceType.LIGHT_WITH_BRIGHTNESS})
    assert d1.color_modes == {ColorMode.ONOFF, ColorMode.BRIGHTNESS}
    assert "brightness" in d1.converters

    # с температурой цвета
    d2 = LightDevice({"id": 3, "nt": NodeType.MESH, "type": DeviceType.LIGHT_WITH_COLOR_TEMP})
    assert ColorMode.BRIGHTNESS in d2.color_modes
    assert ColorMode.COLOR_TEMP in d2.color_modes
    assert "color_temp" in d2.converters

    # RGB
    d3 = LightDevice({"id": 4, "nt": NodeType.MESH, "type": DeviceType.LIGHT_WITH_COLOR})
    assert ColorMode.RGB in d3.color_modes
    assert "rgb_color" in d3.converters

    # LIGHT_WITH_ZOOM_CT has brightness + color_temp + angel
    d4 = LightDevice({"id": 5, "nt": NodeType.MESH, "type": DeviceType.LIGHT_WITH_ZOOM_CT})
    assert ColorMode.BRIGHTNESS in d4.color_modes
    assert ColorMode.COLOR_TEMP in d4.color_modes
    assert "brightness" in d4.converters
    assert "color_temp" in d4.converters
    assert "angel" in d4.converters


def test_motiondevice_adds_luminance_for_cids_73():
    node = {
        "id": 1,
        "nt": NodeType.MESH,
        "type": DeviceType.MOTION_WITH_LIGHT,
        "cids": [73],
    }
    dev = MotionDevice(node)

    # motion, events, light
    assert "motion" in dev.converters
    assert "light" in dev.converters
    # и наш дополнительный luminance
    assert "luminance" in dev.converters
    lum = dev.converters["luminance"]
    assert isinstance(lum, PropConv)
    assert lum.unit_of_measurement == "lx"
    assert lum.device_class == "illuminance"


def test_motiondevice_handles_none_cids():
    """MotionDevice must not crash when node has no 'cids' key."""
    node = {
        "id": 1,
        "nt": NodeType.MESH,
        "type": DeviceType.MOTION_SENSOR,
        # no 'cids' key at all
    }
    dev = MotionDevice(node)
    assert "motion" in dev.converters
    assert "luminance" not in dev.converters


def test_contactdevice_converters():
    dev = ContactDevice({"id": 1, "nt": NodeType.MESH, "type": DeviceType.MAGNET_SENSOR})
    assert "contact" in dev.converters
    assert "contact.open" in dev.converters
    assert "contact.close" in dev.converters


def test_coverdevice_adds_reverse_when_rs_in_prop_params():
    dev = CoverDevice({"id": 1, "nt": NodeType.MESH, "type": DeviceType.CURTAIN})
    # базовые конвертеры
    assert "motor" in dev.converters
    assert "position" in dev.converters
    assert "current_position" in dev.converters

    # reverse нет, пока нет 'rs'
    assert "reverse" not in dev.converters

    # добавляем rs и вызываем setup_converters ещё раз
    dev.prop = {"params": {"rs": True}}
    dev.setup_converters()
    assert "reverse" in dev.converters
    assert isinstance(dev.converters["reverse"], PropBoolConv)


def test_relaydevice_switches_and_switch_power():
    dev = RelayDevice({"id": 1, "nt": NodeType.MESH, "type": DeviceType.RELAY_DOUBLE})
    # задаём параметры
    dev.prop = {"params": {"1-p": True, "2-p": False}}

    # switch_power читает prop_params
    assert dev.switch_power(1) is True
    assert dev.switch_power(2) is False

    switches = dev.switches
    assert switches == {1: True, 2: False}


def test_switchpaneldevice_uses_sp_and_backlight():
    dev = SwitchPanelDevice({"id": 1, "nt": NodeType.MESH, "type": DeviceType.SWITCH_PANEL})
    dev.prop = {"params": {"1-sp": True, "0-blp": True}}
    dev.setup_converters()

    # switch_power переопределён и читает sp
    assert dev.switch_power(1) is True
    # конвертеры по sp + backlight
    assert "switch" in dev.converters or "switch1" in dev.converters
    assert "backlight" in dev.converters


def test_relaydoubledevice_has_two_switches():
    dev = RelayDoubleDevice({"id": 1, "nt": NodeType.MESH, "type": DeviceType.RELAY_DOUBLE})
    assert "switch1" in dev.converters
    assert "switch2" in dev.converters


def test_wifipaneldevice_preserves_gateway_name_and_input_node():
    node = {
        "id": 5,
        "nt": NodeType.MESH,
        "type": DeviceType.RELAY_DOUBLE,
        "n": "Kitchen Panel",
    }

    dev = WifiPanelDevice(node)

    assert dev.name == "Kitchen Panel"
    assert node["type"] == DeviceType.RELAY_DOUBLE


@pytest.mark.asyncio
async def test_wifipaneldevice_set_prop_uses_device_set_prop():
    node = {"id": 5, "nt": NodeType.MESH, "type": DeviceType.RELAY_DOUBLE}
    dev = WifiPanelDevice(node)
    gw = FakeGateway(host="10.0.0.1")
    dev.gateways.append(gw)

    await dev.set_prop(foo="bar")

    assert len(gw.sent) == 1
    method, _params, _wait_result, kwargs = gw.sent[0]
    assert method == "device_set.prop"  # переопределён
    node = kwargs["nodes"][0]
    assert node["id"] == dev.id
    assert node["foo"] == "bar"


def test_climatedevice_converters():
    dev = ClimateDevice({"id": 1, "nt": NodeType.MESH, "type": DeviceType.AIR_CONDITIONER})
    # базовый climate конвертер
    assert "climate" in dev.converters
    assert "is_on" in dev.converters
    assert "current_temperature" in dev.converters
    assert "target_temperature" in dev.converters
    assert "mode" in dev.converters
    assert "fan_mode" in dev.converters

    mode_conv = dev.converters["mode"]
    assert isinstance(mode_conv, PropMapConv)
    assert mode_conv.map[1] == HVACMode.COOL

    fan_conv = dev.converters["fan_mode"]
    assert isinstance(fan_conv, PropMapConv)
    assert fan_conv.map[1] == FAN_HIGH
    assert fan_conv.map[2] == FAN_MEDIUM
    assert fan_conv.map[4] == FAN_LOW


@pytest.mark.asyncio
async def test_gatewaydevice_add_scene_adds_sceneconv():
    gw = FakeGateway()
    gwdev = GatewayDevice(gw)

    # привяжем gateway к устройству, чтобы property gateway при желании работал
    gwdev.gateways.append(gw)

    await gwdev.add_scene({"id": 7, "n": "Scene 7"})
    key = "scene_7"
    assert key in gwdev.converters
    assert isinstance(gwdev.converters[key], SceneConv)


@pytest.mark.asyncio
async def test_gatewaydevice_add_scene_is_idempotent_for_duplicate_topology():
    gw = FakeGateway()
    gwdev = GatewayDevice(gw)
    gwdev.gateways.append(gw)

    await gwdev.add_scene({"id": 7, "n": "Scene 7"})
    conv = gwdev.converters["scene_7"]
    setup_calls_after_first = len(gw.setup_entity_calls)

    await gwdev.add_scene({"id": 7, "n": "Scene 7 updated"})

    assert gwdev.converters["scene_7"] is conv
    assert conv.node["n"] == "Scene 7 updated"
    assert len(gw.setup_entity_calls) == setup_calls_after_first


# ---------- State verification (P0 bug regression) ----------


def _make_light_device() -> LightDevice:
    """Helper: create a LightDevice with a FakeHass attached."""
    dev = LightDevice({"id": 42, "nt": NodeType.MESH, "type": DeviceType.LIGHT_WITH_COLOR_TEMP})
    dev.hass = FakeHass()  # type: ignore[assignment]
    return dev


@pytest.mark.asyncio
async def test_prop_changed_cancels_verify_task_when_state_matches():
    """prop_changed должен отменять _verify_task, когда p совпадает с ожидаемым.

    Регрессионный тест для бага: actual p=None из-за того, что код читал
    data.get('p') вместо data.get('params', {}).get('p').
    """
    dev = _make_light_device()

    loop = asyncio.get_running_loop()
    cancelled = []

    async def _fake_verify_later():
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    dev._verify_task = loop.create_task(_fake_verify_later())
    # Дать задаче один тик, чтобы она стартовала и встала на await asyncio.sleep(10)
    await asyncio.sleep(0)

    dev._expected_state = {"params": {"p": True}, "timestamp": 0}

    # gateway_post.prop приходит с вложенным params (реальный формат сообщения)
    node = {"id": 42, "nt": 2, "pid": 1, "params": {"p": True, "l": 80}}
    await dev.prop_changed(node)

    # Дать задаче тик, чтобы обработать CancelledError
    await asyncio.sleep(0)

    assert dev._expected_state is None, (
        "expected_state должен быть сброшен, когда p совпадает"
    )
    assert cancelled, "Verify task должен был получить CancelledError"


@pytest.mark.asyncio
async def test_prop_changed_does_not_cancel_verify_task_when_state_mismatches():
    """prop_changed НЕ должен отменять _verify_task, если p не совпадает."""
    dev = _make_light_device()

    loop = asyncio.get_running_loop()
    cancelled = []

    async def _fake_verify_later():
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    dev._verify_task = loop.create_task(_fake_verify_later())
    # Дать задаче стартовать
    await asyncio.sleep(0)

    dev._expected_state = {"params": {"p": True}, "timestamp": 0}

    # Приходит p=False — не совпадает с ожидаемым True
    node = {"id": 42, "nt": 2, "params": {"p": False}}
    await dev.prop_changed(node)

    await asyncio.sleep(0)

    # Задача должна быть жива (не отменена), expected_state не сброшен
    assert not cancelled, "Verify task НЕ должен быть отменён при несовпадении"
    assert dev._expected_state is not None, "expected_state должен остаться"

    # Cleanup
    dev._verify_task.cancel()
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_verify_state_later_reads_params_not_root(monkeypatch):
    """_verify_state_later должен читать power из prop_params (params.p), не из корня prop."""
    dev = _make_light_device()
    gw = FakeGateway()
    dev.gateways.append(gw)  # type: ignore[arg-type]

    # prop содержит p ТОЛЬКО внутри params (как в реальности после self.prop.update(node))
    dev.prop = {"id": 42, "nt": 2, "params": {"p": True, "l": 80}}
    dev._expected_state = {"params": {"p": True}, "timestamp": 0}

    corrected = []
    original_send = gw.send

    async def tracking_send(method, params=None, wait_result=True, **kwargs):
        corrected.append(method)
        return await original_send(method, params=params, wait_result=wait_result, **kwargs)

    gw.send = tracking_send  # type: ignore[method-assign]

    async def fast_sleep(_):
        return

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)

    # Вызываем verify сразу (attempt=0) — state совпадает, команда НЕ должна слаться
    await dev._verify_state_later({"p": True}, "gateway_set.prop", {"id": 42, "set": {"p": True}}, attempt=0)

    assert corrected == [], (
        f"Команда коррекции НЕ должна была быть отправлена, так как state совпадает. Sent: {corrected}"
    )


# ---------- Fix 1: actual p=None should not trigger retry ----------


@pytest.mark.asyncio
async def test_verify_state_later_skips_retry_when_actual_is_none(monkeypatch):
    """Когда actual_power is None (устройство не прислало prop), не должно быть retry-команды.

    Регрессионный тест для бага: устройства без gateway_post.prop (например mesh-узлы
    с нестабильным каналом) вызывали бесконечный спам WARNING + retry команды,
    поскольку None != bool всегда True.
    """
    dev = _make_light_device()
    gw = FakeGateway()
    dev.gateways.append(gw)  # type: ignore[arg-type]

    # prop не содержит 'p' — устройство никогда не присылало gateway_post.prop
    dev.prop = {"id": 42, "nt": 2}  # no 'params' key at all
    dev._expected_state = {"params": {"p": False}, "timestamp": 0}

    sent_commands = []

    async def tracking_send(method, params=None, wait_result=True, **kwargs):
        sent_commands.append(method)
        return {"ok": True}

    gw.send = tracking_send  # type: ignore[method-assign]

    async def fast_sleep(_):
        return

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)

    # Simulate timeout: prop_params.get('p') returns None (device never confirmed)
    await dev._verify_state_later({"p": False}, "gateway_set.prop", {"id": 42, "set": {"p": False}}, attempt=0)

    assert sent_commands == [], (
        "Не должно быть retry-команды, когда устройство не прислало подтверждения (actual=None)"
    )


@pytest.mark.asyncio
async def test_verify_state_later_skips_retry_when_actual_is_none_on_true(monkeypatch):
    """Аналогично: actual p=None при expected p=True → тоже не ретраить."""
    dev = _make_light_device()
    gw = FakeGateway()
    dev.gateways.append(gw)  # type: ignore[arg-type]

    dev.prop = {}  # no params at all
    dev._expected_state = {"params": {"p": True}, "timestamp": 0}

    sent_commands = []

    async def tracking_send(method, params=None, wait_result=True, **kwargs):
        sent_commands.append(method)
        return {"ok": True}

    gw.send = tracking_send  # type: ignore[method-assign]

    async def fast_sleep(_):
        return

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)

    await dev._verify_state_later({"p": True}, "gateway_set.prop", {"id": 42, "set": {"p": True}}, attempt=0)

    assert sent_commands == []


# ---------- Fix 3: stale verify task should not warn when expected_state changed ----------


@pytest.mark.asyncio
async def test_verify_state_later_skips_warning_when_expected_state_changed(monkeypatch):
    """Если после расписания верификации пришла новая команда и _expected_state изменился,
    старая verify-задача не должна логировать WARNING и слать retry."""
    dev = _make_light_device()
    gw = FakeGateway()
    dev.gateways.append(gw)  # type: ignore[arg-type]

    # Gateway reported p=True (the NEW command succeeded)
    dev.prop = {"id": 42, "nt": 2, "params": {"p": True}}

    # OLD verify was expecting p=False, but NEW command changed expected to p=True
    dev._expected_state = {"params": {"p": True}, "timestamp": 0}  # newer command's expectation

    sent_commands = []

    async def tracking_send(method, params=None, wait_result=True, **kwargs):
        sent_commands.append(method)
        return {"ok": True}

    gw.send = tracking_send  # type: ignore[method-assign]

    async def fast_sleep(_):
        return

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)

    # Old task: was verifying p=False, but _expected_state now says True
    await dev._verify_state_later({"p": False}, "gateway_set.prop", {"id": 42, "set": {"p": False}}, attempt=0)

    assert sent_commands == [], (
        "Стale verify-задача не должна слать retry когда expected_state изменился"
    )


# ---------- Expanded state verification tests ----------


@pytest.mark.asyncio
async def test_verify_state_later_retries_on_mismatch(monkeypatch):
    """When actual power mismatches expected, _verify_state_later should send a retry command
    and increment gateway stats counters."""
    from custom_components.yeelight_pro.core.gateway import GatewayStatistics

    dev = _make_light_device()
    gw = FakeGateway()
    gw.stats = GatewayStatistics()
    dev.gateways.append(gw)  # type: ignore[arg-type]

    # Device reported p=False, but we expected p=True → mismatch
    dev.prop = {"id": 42, "nt": 2, "params": {"p": False}}
    dev._expected_state = {"params": {"p": True}, "timestamp": 0}
    # The echo gate only lets a correction through once the device has actually
    # reported since the command went out.
    dev._prop_echo_at = time.monotonic()

    retry_node = {"id": 42, "set": {"p": True}}
    async def fast_sleep(_):
        return

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)

    await dev._verify_state_later(
        {"p": True}, "gateway_set.prop", retry_node, attempt=0, sent_at=0.0,
    )

    # One correction for the one disagreement the device actually reported.
    assert len(gw.sent) == 1
    method, _params, _wait, kwargs = gw.sent[0]
    assert method == "gateway_set.prop"
    assert kwargs.get("nodes") == [retry_node]

    # Stats should be updated
    assert gw.stats.state_mismatches == 1
    assert gw.stats.state_corrections == 1

    # Под ленивым планированием (Python 3.11) звено цепочки ещё не выполнялось;
    # при eager-старте оно уже отработало синхронно и обнулило _verify_task.
    if dev._verify_task is not None:
        await dev._verify_task

    # The device said nothing after the correction, so the next attempt has no
    # evidence to act on and the chain releases the shared state instead of
    # resending against a stale cache.
    assert dev._expected_state is None
    assert dev._verify_task is None


@pytest.mark.asyncio
async def test_verify_state_later_retries_on_ct_mismatch(monkeypatch):
    """A color-temp command whose echo disagrees must be retried, like power."""
    from custom_components.yeelight_pro.core.gateway import GatewayStatistics

    dev = _make_light_device()
    gw = FakeGateway()
    gw.stats = GatewayStatistics()
    dev.gateways.append(gw)  # type: ignore[arg-type]

    dev.prop["params"] = {"p": True, "ct": 3000}   # device currently at ct=3000
    dev._expected_state = {"params": {"p": True, "ct": 4000}, "timestamp": 0}
    dev._prop_echo_at = time.monotonic()

    async def fast_sleep(_):
        return

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)

    node = {"id": 42, "nt": 2, "set": {"p": True, "ct": 4000}}
    await dev._verify_state_later(
        {"p": True, "ct": 4000}, "gateway_set.prop", node, attempt=0, sent_at=0.0,
    )

    assert len(gw.sent) == 1, "retry command must be sent on ct mismatch"
    method, _params, _wait, kwargs = gw.sent[0]
    assert method == "gateway_set.prop"
    retried_node = kwargs.get("nodes")[0]
    assert retried_node["set"] == {"ct": 4000}, (
        "retry must resend the mismatched ct, and only what is still wrong"
    )


@pytest.mark.asyncio
async def test_verify_state_later_exhausts_retries(monkeypatch):
    """After STATE_VERIFY_RETRIES attempts, should log error and clear _expected_state."""
    dev = _make_light_device()
    gw = FakeGateway()
    dev.gateways.append(gw)  # type: ignore[arg-type]

    dev.prop = {"params": {"p": False}}
    dev._expected_state = {"params": {"p": True}, "timestamp": 0}

    retry_node = {"id": 42, "set": {"p": True}}
    # Call with attempt == STATE_VERIFY_RETRIES (exhausted)
    async def fast_sleep(_):
        return

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)

    await dev._verify_state_later({"p": True}, "gateway_set.prop", retry_node, attempt=STATE_VERIFY_RETRIES)

    # No retry command should be sent — retries exhausted
    assert gw.sent == []
    # _expected_state should be cleared
    assert dev._expected_state is None


@pytest.mark.asyncio
async def test_set_prop_schedules_verification_for_power_command():
    """set_prop should schedule a verification task when power state is being set."""
    dev = _make_light_device()
    gw = FakeGateway()
    dev.gateways.append(gw)  # type: ignore[arg-type]

    assert dev._verify_task is None
    assert dev._expected_state is None

    await dev.set_prop(set={"p": True})

    # Verification task should be scheduled
    assert dev._verify_task is not None
    assert not dev._verify_task.done()
    assert dev._expected_state is not None
    assert dev._expected_state['params']['p'] is True

    # Cleanup
    dev._verify_task.cancel()
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_set_prop_schedules_verification_for_non_power_command():
    """Verification now covers every set property, not just power.

    A brightness-only command must still schedule verification so a dropped
    ``l`` command is detected and retried like a dropped ``p`` command was.
    """
    dev = _make_light_device()
    gw = FakeGateway()
    dev.gateways.append(gw)  # type: ignore[arg-type]

    await dev.set_prop(set={"l": 50})

    assert dev._verify_task is not None
    assert not dev._verify_task.done()
    assert dev._expected_state is not None
    assert dev._expected_state["params"] == {"l": 50}

    # Cleanup
    dev._verify_task.cancel()
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_set_prop_does_not_schedule_verification_for_empty_set():
    """An empty set payload has nothing to verify, so no task is scheduled."""
    dev = _make_light_device()
    gw = FakeGateway()
    dev.gateways.append(gw)  # type: ignore[arg-type]

    await dev.set_prop(set={})

    assert dev._verify_task is None
    assert dev._expected_state is None


@pytest.mark.asyncio
async def test_set_prop_cancels_previous_verification():
    """set_prop should cancel a previous verification task before scheduling a new one."""
    dev = _make_light_device()
    gw = FakeGateway()
    dev.gateways.append(gw)  # type: ignore[arg-type]

    # First command: turn on
    await dev.set_prop(set={"p": True})
    first_task = dev._verify_task
    assert first_task is not None

    # Second command: turn off — should cancel first task
    await dev.set_prop(set={"p": False})
    second_task = dev._verify_task
    assert second_task is not None
    assert second_task is not first_task

    # First task should be cancelled
    await asyncio.sleep(0)
    assert first_task.cancelled()

    # Expected state should reflect the latest command
    assert dev._expected_state['params']['p'] is False

    # Cleanup
    second_task.cancel()
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_set_prop_retry_chain_survives_eager_task_start(monkeypatch):
    """Регрессия: цепочка повторов не должна обрываться после первой попытки.

    hass.async_create_task стартует корутину немедленно (eager_start=True), то
    есть тело _verify_state_later выполняется ДО присваивания self._verify_task.
    Прежний код определял владение цепочкой через `self._verify_task is
    current_task`, что в реальном HA всегда давало False — вторая попытка
    никогда не планировалась и ошибка «verification failed» не логировалась.
    """
    from custom_components.yeelight_pro.core import device as device_module
    from custom_components.yeelight_pro.core.gateway import GatewayStatistics

    monkeypatch.setattr(device_module, "STATE_VERIFY_TIMEOUT", 0.01)
    monkeypatch.setattr(device_module, "STATE_VERIFY_GRACE", 0.01)

    dev = _make_light_device()
    gw = FakeGateway()
    gw.stats = GatewayStatistics()
    dev.gateways.append(gw)  # type: ignore[arg-type]

    # Устройство отвечает на каждую команду, но упорно сообщает p=False:
    # это настоящее расхождение, а не молчание, поэтому коррекция уместна.
    dev.prop = {"id": 42, "nt": 2, "params": {"p": False}}

    async def echo_disagreement(method, params=None, wait_result=True, **kwargs):
        gw.sent.append((method, params, wait_result, kwargs))
        await dev.prop_changed({"id": 42, "params": {"p": False}})
        return {"ok": True}

    gw.send = echo_disagreement  # type: ignore[assignment]

    await dev.set_prop(set={"p": True})
    await asyncio.sleep(0.2)

    # Исходная команда + по одной коррекции на каждую разрешённую попытку.
    assert len(gw.sent) == 1 + STATE_VERIFY_RETRIES
    assert gw.stats.state_corrections == STATE_VERIFY_RETRIES
    # Цепочка исчерпана → общее состояние верификации освобождено.
    assert dev._expected_state is None
    assert dev._verify_task is None


@pytest.mark.asyncio
async def test_pending_correction_cannot_land_after_a_new_command(monkeypatch):
    """Новая команда обязана отменять верификацию ДО отправки, а не после.

    Раньше отмена стояла после await gateway.send(), из-за чего на время
    отправки (а с ретраями — дольше) оставалось окно: старая коррекция успевала
    сработать и прилететь на лампу ПОСЛЕ новой команды. Для пользователя это
    выглядит как «нажал выключатель, а свет сделал противоположное».
    """
    from custom_components.yeelight_pro.core import device as device_module
    from custom_components.yeelight_pro.core.gateway import GatewayStatistics

    monkeypatch.setattr(device_module, "STATE_VERIFY_TIMEOUT", 0.05)

    dev = _make_light_device()

    class SlowGateway(FakeGateway):
        """Отправка занимает дольше, чем дедлайн верификации."""

        async def send(self, method, params=None, wait_result=True, **kwargs):
            self.sent.append((method, params, wait_result, kwargs))
            await asyncio.sleep(0.2)
            return {"ok": True}

    gw = SlowGateway()
    gw.stats = GatewayStatistics()
    dev.gateways.append(gw)  # type: ignore[arg-type]

    dev.prop = {"id": 42, "nt": 2, "params": {"p": False}}

    # Команда 1: включить. Устройство отвечает, но сообщает p=False —
    # настоящее расхождение, эхо-гейт открыт, коррекция была бы законной.
    await dev.set_prop(set={"p": True})
    await dev.prop_changed({"id": 42, "params": {"p": False}})

    # Команда 2: выключить. Дедлайн верификации команды 1 истекает прямо
    # посреди её отправки.
    await dev.set_prop(set={"p": False})
    await asyncio.sleep(0.1)

    methods = [(m, kwargs.get("nodes")) for m, _p, _w, kwargs in gw.sent]
    assert len(gw.sent) == 2, f"коррекция не должна была уйти: {methods}"
    assert gw.sent[0][3]["nodes"] == [{"id": 42, "nt": 2, "set": {"p": True}}]
    assert gw.sent[1][3]["nodes"] == [{"id": 42, "nt": 2, "set": {"p": False}}]
    assert gw.stats.state_corrections == 0

    await dev.async_cancel_verify_task()


@pytest.mark.asyncio
async def test_no_correction_while_device_has_not_reported(monkeypatch):
    """Регрессия: молчание устройства — не доказательство провала команды.

    prop_params обновляется только через gateway_post.prop. Пока эхо не пришло,
    кэш хранит ДОкомандный снимок, поэтому сравнение с ним всегда «расходится» и
    прежний код слал дубликат команды на лампу. На реальном железе эхо приходит
    за 0.97-4.34 с, так что любой фиксированный дедлайн иногда истекает раньше.
    """
    from custom_components.yeelight_pro.core import device as device_module
    from custom_components.yeelight_pro.core.gateway import GatewayStatistics

    monkeypatch.setattr(device_module, "STATE_VERIFY_TIMEOUT", 0.01)

    dev = _make_light_device()
    gw = FakeGateway()
    gw.stats = GatewayStatistics()
    dev.gateways.append(gw)  # type: ignore[arg-type]

    # Лампа была выключена; шлём включение, эхо задерживается дольше дедлайна.
    dev.prop = {"id": 42, "nt": 2, "params": {"p": False, "l": 80, "ct": 4000}}

    await dev.set_prop(set={"p": True, "l": 80, "ct": 4000})
    await asyncio.sleep(0.15)

    assert len(gw.sent) == 1, "дубликат команды не должен уходить на лампу"
    assert gw.stats.state_mismatches == 0
    assert gw.stats.state_corrections == 0
    assert dev._expected_state is None
    assert dev._verify_task is None

    # Опоздавшее эхо приходит уже после дедлайна — это нормальный путь, а не сбой.
    await dev.prop_changed({"id": 42, "params": {"p": True, "l": 80, "ct": 4000}})
    assert dev.prop_params["p"] is True
    assert len(gw.sent) == 1


@pytest.mark.asyncio
async def test_verify_state_later_aborts_when_epoch_superseded(monkeypatch):
    """Устаревший запуск не должен ни слать коррекцию, ни трогать чужое состояние."""
    from custom_components.yeelight_pro.core.gateway import GatewayStatistics

    dev = _make_light_device()
    gw = FakeGateway()
    gw.stats = GatewayStatistics()
    dev.gateways.append(gw)  # type: ignore[arg-type]

    dev.prop = {"id": 42, "nt": 2, "params": {"p": False}}

    stale_epoch = dev._verify_epoch
    # Пока эта задача спала, та же самая команда была отправлена повторно: epoch
    # сдвинулся, а params ожидания совпадают — проверка на «устаревшее ожидание»
    # такой случай не ловит, отличает запуски только epoch.
    dev._verify_epoch += 1
    dev._expected_state = {"params": {"p": True}, "timestamp": 1}
    dev._prop_echo_at = time.monotonic()
    sentinel_task = object()
    dev._verify_task = sentinel_task  # type: ignore[assignment]

    async def fast_sleep(_):
        return

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)

    await dev._verify_state_later(
        {"p": True}, "gateway_set.prop", {"id": 42, "set": {"p": True}},
        epoch=stale_epoch, sent_at=0.0,
    )

    assert gw.sent == [], "устаревшая задача не должна слать коррекцию"
    assert gw.stats.state_mismatches == 0
    # Ожидание и задача более новой команды остались нетронутыми.
    assert dev._expected_state == {"params": {"p": True}, "timestamp": 1}
    assert dev._verify_task is sentinel_task


@pytest.mark.asyncio
async def test_verify_state_later_skips_resend_when_echo_lands_late(monkeypatch):
    """Эхо, доставленное на последней уступке цикла, отменяет коррекцию.

    Таймер верификации и читающий сокет просыпаются в одной пачке колбэков, и
    порядок между ними произволен. Перед отправкой коррекции код уступает
    управление и перечитывает params — подтверждённая команда не должна
    отправляться повторно.
    """
    from custom_components.yeelight_pro.core.gateway import GatewayStatistics

    dev = _make_light_device()
    gw = FakeGateway()
    gw.stats = GatewayStatistics()
    dev.gateways.append(gw)  # type: ignore[arg-type]

    dev.prop = {"id": 42, "nt": 2, "params": {"p": False}}
    dev._expected_state = {"params": {"p": True}, "timestamp": 0}
    dev._prop_echo_at = time.monotonic()

    calls = []

    async def scripted_sleep(delay):
        calls.append(delay)
        if len(calls) == 2:
            # Уступка перед отправкой: эхо доезжает именно здесь.
            dev.prop["params"]["p"] = True

    monkeypatch.setattr(asyncio, "sleep", scripted_sleep)

    await dev._verify_state_later(
        {"p": True}, "gateway_set.prop", {"id": 42, "set": {"p": True}},
        attempt=0, sent_at=0.0,
    )

    assert gw.sent == [], "коррекция не нужна: состояние уже догнало ожидание"
    assert gw.stats.state_corrections == 0
    assert dev._expected_state is None
    assert dev._verify_task is None


@pytest.mark.asyncio
async def test_cancel_verify_task_clears_pending_verification():
    """Explicit cleanup should cancel and clear the pending verification task."""
    dev = _make_light_device()
    gw = FakeGateway()
    dev.gateways.append(gw)  # type: ignore[arg-type]

    await dev.set_prop(set={"p": True})

    verify_task = dev._verify_task
    assert verify_task is not None
    assert dev._expected_state is not None

    await dev.async_cancel_verify_task()

    assert dev._verify_task is None
    assert dev._expected_state is None
    assert verify_task.cancelled()


@pytest.mark.asyncio
async def test_set_prop_no_verification_when_verify_false():
    """set_prop with verify=False should not schedule verification."""
    dev = _make_light_device()
    gw = FakeGateway()
    dev.gateways.append(gw)  # type: ignore[arg-type]

    await dev.set_prop(set={"p": True}, verify=False)

    assert dev._verify_task is None
    assert dev._expected_state is None


@pytest.mark.asyncio
async def test_set_prop_no_verification_when_send_fails():
    """set_prop should not schedule verification when gateway.send returns None."""
    dev = _make_light_device()

    class FailGateway(FakeGateway):
        async def send(self, method, params=None, wait_result=True, **kwargs):
            return None

    gw = FailGateway()
    dev.gateways.append(gw)  # type: ignore[arg-type]

    await dev.set_prop(set={"p": True})

    assert dev._verify_task is None
    assert dev._expected_state is None


# ---------- Partial params merge ----------


@pytest.mark.asyncio
async def test_prop_changed_merges_partial_params():
    """A partial params update must not wipe previously known params keys."""
    dev = XDevice({"id": 42, "nt": 2, "type": 0})
    await dev.prop_changed({"params": {"p": True, "ct": 4000, "l": 80}})
    await dev.prop_changed({"params": {"p": False}})

    assert dev.prop_params == {"p": False, "ct": 4000, "l": 80}


# ---------- verification ownership ----------


@pytest.mark.asyncio
async def test_slow_older_command_does_not_take_over_verification():
    """ON's ack arrives after OFF was sent: ON must not schedule a check that would
    later 'correct' the light back on."""
    dev = _make_light_device()

    class AckGateway(FakeGateway):
        def __init__(self):
            super().__init__()
            self.acks = {}

        async def send(self, method, params=None, wait_result=True, **kwargs):
            p = kwargs["nodes"][0]["set"]["p"]
            self.acks[p] = asyncio.get_running_loop().create_future()
            return await self.acks[p]

    gw = AckGateway()
    dev.gateways.append(gw)  # type: ignore[arg-type]

    on = asyncio.create_task(dev.set_prop(set={"p": True}))
    await asyncio.sleep(0)
    off = asyncio.create_task(dev.set_prop(set={"p": False}))
    await asyncio.sleep(0)

    gw.acks[False].set_result({"ok": True})
    await off
    gw.acks[True].set_result({"ok": True})  # the late ON ack
    await on

    assert dev._expected_state["params"] == {"p": False}
    await dev.async_cancel_verify_task()


@pytest.mark.asyncio
async def test_superseded_retry_success_does_not_verify_older_intent():
    """Older {p:True, c:255} is still in flight when a newer {p:False} goes out,
    and the older send resolves (truthy) AFTER the newer one - as when the
    gateway's superseded retry resends the leftover keys. The older set_prop must
    not schedule a check of p:True."""
    dev = _make_light_device()

    class AckGateway(FakeGateway):
        def __init__(self):
            super().__init__()
            self.acks = {}

        async def send(self, method, params=None, wait_result=True, **kwargs):
            p = kwargs["nodes"][0]["set"]["p"]
            self.acks[p] = asyncio.get_running_loop().create_future()
            return await self.acks[p]

    gw = AckGateway()
    dev.gateways.append(gw)  # type: ignore[arg-type]

    old = asyncio.create_task(dev.set_prop(set={"p": True, "c": 255}))
    await asyncio.sleep(0)
    new = asyncio.create_task(dev.set_prop(set={"p": False}))
    await asyncio.sleep(0)

    gw.acks[False].set_result({"ok": True})
    await new
    gw.acks[True].set_result({"ok": True})  # retry of the leftover {c:255}
    await old

    params = dev._expected_state["params"]
    assert params["p"] is False
    # c:255 is carried over by the newer set_prop merging the older command's
    # still-unconfirmed keys into its expectation.
    assert params == {"p": False, "c": 255}
    await dev.async_cancel_verify_task()


@pytest.mark.asyncio
async def test_commands_on_one_device_are_all_verified():
    """'All off' on a 2-gang panel: both channels must stay under verification."""
    dev = make_xdevice()
    gw = FakeGateway()
    dev.gateways.append(gw)  # type: ignore[arg-type]

    await asyncio.gather(
        dev.set_prop(set={"1-sp": False}),
        dev.set_prop(set={"2-sp": False}),
    )

    assert dev._expected_state["params"] == {"1-sp": False, "2-sp": False}
    await dev.async_cancel_verify_task()


@pytest.mark.asyncio
async def test_cancelled_send_releases_expectation():
    """A set_prop cancelled mid-send must not leave its keys to be merged into
    (and later 'corrected' by) the next command's verification."""
    dev = _make_light_device()

    class HangGateway(FakeGateway):
        async def send(self, method, params=None, wait_result=True, **kwargs):
            await asyncio.get_running_loop().create_future()

    dev.gateways.append(HangGateway())  # type: ignore[arg-type]

    task = asyncio.create_task(dev.set_prop(set={"p": True}))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert dev._expected_state is None

    dev.gateways.clear()
    dev.gateways.append(FakeGateway())  # type: ignore[arg-type]
    await dev.set_prop(set={"l": 50})

    assert dev._expected_state["params"] == {"l": 50}
    await dev.async_cancel_verify_task()


# ---------- read-back on silence ----------


@pytest.mark.asyncio
async def test_silent_device_is_read_back_and_corrected(monkeypatch):
    """Acked but never executed: no echo ever comes. Read the state and fix it."""
    from custom_components.yeelight_pro.core import device as device_module
    from custom_components.yeelight_pro.core.gateway import GatewayStatistics

    monkeypatch.setattr(device_module, "STATE_VERIFY_TIMEOUT", 0.01)

    class DroppingGateway(FakeGateway):
        """Acks everything; the mesh drops the first command only. Never echoes."""

        def __init__(self):
            super().__init__()
            self.stats = GatewayStatistics()
            self.lamp = {"p": False}

        async def send(self, method, params=None, wait_result=True, **kwargs):
            self.sent.append((method, params, wait_result, kwargs))
            if len(self.sent) > 1:
                self.lamp.update(kwargs["nodes"][0]["set"])
            return {"ok": True}

        async def get_node(self, node_id, wait_result=False):
            self.get_node_calls.append((node_id, wait_result))
            return {"id": 9001, "nodes": [{"id": node_id, "params": dict(self.lamp)}]}

    dev = _make_light_device()
    gw = DroppingGateway()
    dev.gateways.append(gw)  # type: ignore[arg-type]
    dev.prop = {"id": 42, "nt": 2, "params": {"p": False}}

    await dev.set_prop(set={"p": True})
    await asyncio.sleep(0.2)

    assert gw.get_node_calls[0] == (42, True)
    assert len(gw.sent) == 2  # the dropped command and one correction
    assert gw.sent[1][3]["nodes"] == [{"id": 42, "nt": 2, "set": {"p": True}}]
    assert gw.stats.state_corrections == 1
    assert dev._expected_state is None
    assert dev._verify_task is None


@pytest.mark.asyncio
async def test_silent_device_confirmed_by_read_back_is_not_resent(monkeypatch):
    """A no-op command (lamp already on) never echoes either; read-back confirms it."""
    from custom_components.yeelight_pro.core import device as device_module
    from custom_components.yeelight_pro.core.gateway import GatewayStatistics

    monkeypatch.setattr(device_module, "STATE_VERIFY_TIMEOUT", 0.01)

    class OnGateway(FakeGateway):
        async def get_node(self, node_id, wait_result=False):
            self.get_node_calls.append((node_id, wait_result))
            return {"id": 9001, "nodes": [{"id": node_id, "params": {"p": True}}]}

    dev = _make_light_device()
    gw = OnGateway()
    gw.stats = GatewayStatistics()
    dev.gateways.append(gw)  # type: ignore[arg-type]
    dev.prop = {"id": 42, "nt": 2, "params": {"p": True}}

    await dev.set_prop(set={"p": True})
    await asyncio.sleep(0.05)

    assert gw.get_node_calls == [(42, True)]
    assert len(gw.sent) == 1
    assert dev._expected_state is None
    assert dev._verify_task is None


class _LampGateway(FakeGateway):
    """Acks every command but never echoes; answers read-back from `lamp`.

    `obeys` decides whether a command changes the lamp, `wrapped` whether the
    read-back node carries its state like a topology node (inside `prop`).
    """

    def __init__(self, obeys: bool, wrapped: bool, lamp: dict):
        from custom_components.yeelight_pro.core.gateway import GatewayStatistics

        super().__init__()
        self.stats = GatewayStatistics()
        self.obeys = obeys
        self.wrapped = wrapped
        self.lamp = dict(lamp)

    async def send(self, method, params=None, wait_result=True, **kwargs):
        self.sent.append((method, params, wait_result, kwargs))
        if self.obeys:
            self.lamp.update(kwargs["nodes"][0]["set"])
        return {"ok": True}

    async def get_node(self, node_id, wait_result=False):
        self.get_node_calls.append((node_id, wait_result))
        if self.wrapped:
            node = {"id": node_id, "nt": 2, "prop": {"o": True, "params": dict(self.lamp)}}
        else:
            node = {"id": node_id, "params": dict(self.lamp)}
        return {"id": 9001, "nodes": [node]}


_OLD_LAMP = {"p": False, "l": 80, "ct": 4000}
_TURN_ON = {"p": True, "l": 100, "ct": 5500}


async def _run_silent_command(monkeypatch, gw):
    from custom_components.yeelight_pro.core import device as device_module

    monkeypatch.setattr(device_module, "STATE_VERIFY_TIMEOUT", 0.01)
    monkeypatch.setattr(device_module, "STATE_VERIFY_GRACE", 0.01)
    dev = _make_light_device()
    dev.gateways.append(gw)  # type: ignore[arg-type]
    dev.prop = {"id": 42, "o": True, "params": dict(_OLD_LAMP)}
    await dev.set_prop(set=dict(_TURN_ON))
    await asyncio.sleep(0.2)
    return dev


@pytest.mark.asyncio
async def test_read_back_understands_topology_style_reply(monkeypatch, caplog):
    """The gateway may answer gateway_get.node with the node wrapped like in its
    topology. Reading only top-level params missed the new state, so a lamp that
    obeyed was resent the command twice and reported as failed."""
    gw = _LampGateway(obeys=True, wrapped=True, lamp=_OLD_LAMP)

    dev = await _run_silent_command(monkeypatch, gw)

    assert len(gw.sent) == 1
    assert dev.prop_params == _TURN_ON
    assert dev._expected_state is None
    assert "State verification failed" not in caplog.text


@pytest.mark.asyncio
async def test_read_back_topology_style_reply_still_corrects_a_dropped_command(monkeypatch):
    gw = _LampGateway(obeys=False, wrapped=True, lamp=_OLD_LAMP)

    await _run_silent_command(monkeypatch, gw)

    assert len(gw.sent) == 3  # the command and both corrections


@pytest.mark.asyncio
async def test_read_back_without_params_does_not_resend(monkeypatch, caplog):
    """A reply that does not carry the state is no evidence either way."""

    class NoParamsGateway(_LampGateway):
        async def get_node(self, node_id, wait_result=False):
            return {"id": 9001, "nodes": [{"id": node_id, "prop": {"o": True}}]}

    gw = NoParamsGateway(obeys=False, wrapped=True, lamp=_OLD_LAMP)

    dev = await _run_silent_command(monkeypatch, gw)

    assert len(gw.sent) == 1
    assert dev._expected_state is None
    assert "has no params for this device" in caplog.text


@pytest.mark.asyncio
async def test_failed_verification_log_says_where_the_state_came_from(monkeypatch, caplog):
    gw = _LampGateway(obeys=False, wrapped=False, lamp=_OLD_LAMP)

    await _run_silent_command(monkeypatch, gw)

    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert len(errors) == 1
    message = errors[0].getMessage()
    assert message.startswith("[42] State verification failed after 2 retries")
    assert "over 3 commands" in message
    assert "last state from gateway read-back" in message


# ---------- per-channel echoes on multi-gang panels ----------


@pytest.mark.asyncio
async def test_separate_channel_echoes_resolve_verification():
    """'All off' on a 3-gang panel: each channel echoes on its own, and the
    verification must end once every channel has confirmed."""
    dev = make_xdevice()
    dev.prop["params"] = {"1-p": True, "2-p": True, "3-p": True}
    dev.gateways.append(FakeGateway())  # type: ignore[arg-type]

    for i in (1, 2, 3):
        await dev.set_prop(set={f"{i}-p": False})
    task = dev._verify_task
    assert task is not None

    for i in (1, 2, 3):
        await dev.prop_changed({"id": 1, "params": {f"{i}-p": False}})
    await asyncio.sleep(0)

    assert dev._expected_state is None
    assert dev._verify_task is None
    assert task.cancelled()


@pytest.mark.asyncio
async def test_verification_never_undoes_a_later_physical_press(monkeypatch):
    """Channels 1 and 2 confirm OFF, then someone turns channel 1 back on at the
    wall. Verification must leave channel 1 alone and only chase channel 3."""
    from custom_components.yeelight_pro.core import device as device_module
    from custom_components.yeelight_pro.core.gateway import GatewayStatistics

    monkeypatch.setattr(device_module, "STATE_VERIFY_TIMEOUT", 0.01)
    dev = make_xdevice()
    dev.prop["params"] = {"1-p": True, "2-p": True, "3-p": True}
    gw = FakeGateway()
    gw.stats = GatewayStatistics()
    dev.gateways.append(gw)  # type: ignore[arg-type]

    for i in (1, 2, 3):
        await dev.set_prop(set={f"{i}-p": False})
    await dev.prop_changed({"id": 1, "params": {"1-p": False}})
    await dev.prop_changed({"id": 1, "params": {"2-p": False}})
    await dev.prop_changed({"id": 1, "params": {"1-p": True}})  # physical press
    await asyncio.sleep(0.2)

    resent = [kw["nodes"][0]["set"] for _m, _p, _w, kw in gw.sent[3:]]
    assert resent and all(s == {"3-p": False} for s in resent)
    await dev.async_cancel_verify_task()


@pytest.mark.asyncio
async def test_concurrent_channel_commands_are_all_verified():
    """HA's 'all off' on a 3-gang panel runs the three commands concurrently:
    none of the channels may drop out of verification, and only one check runs."""
    dev = make_xdevice()
    dev.gateways.append(FakeGateway())  # type: ignore[arg-type]

    await asyncio.gather(*(dev.set_prop(set={f"{i}-p": False}) for i in (1, 2, 3)))
    await asyncio.sleep(0)

    assert dev._expected_state["params"] == {"1-p": False, "2-p": False, "3-p": False}
    live = [t for t in dev.hass.created_tasks if not t.done()]
    assert live == [dev._verify_task]
    await dev.async_cancel_verify_task()


@pytest.mark.asyncio
async def test_late_report_during_grace(monkeypatch, caplog):
    from custom_components.yeelight_pro.core import device as device_module

    caplog.set_level("DEBUG", logger=device_module.__name__)
    monkeypatch.setattr(device_module, "STATE_VERIFY_TIMEOUT", 0.01)
    gw = _LampGateway(obeys=False, wrapped=False, lamp=_OLD_LAMP)
    dev = _make_light_device()
    dev.gateways.append(gw)
    dev.prop = {"id": 42, "params": dict(_OLD_LAMP)}
    waiting = asyncio.Event()
    original_sleep = asyncio.sleep

    async def sleep(delay):
        if delay == 10.0:
            waiting.set()
        await original_sleep(delay)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    await dev.set_prop(set=dict(_TURN_ON))
    await asyncio.wait_for(waiting.wait(), timeout=1)
    await dev.prop_changed({"id": 42, "params": dict(_TURN_ON)})
    assert len(gw.sent) == len(gw.get_node_calls) == 3
    assert dev._verify_task is dev._expected_state is None
    assert "Late state confirmation" in caplog.text
    assert "via device report" in caplog.text
    assert "State verification failed" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("final", [_TURN_ON, None, {"l": 100}])
async def test_final_read_back_requires_fresh_mismatch(monkeypatch, caplog, final):
    caplog.set_level("DEBUG", logger="custom_components.yeelight_pro.core.device")

    class LateGateway(_LampGateway):
        async def get_node(self, node_id, wait_result=False):
            if len(self.get_node_calls) == 3:
                if final is None:
                    self.get_node_calls.append((node_id, wait_result))
                    return None
                self.lamp = final
            return await super().get_node(node_id, wait_result)

    gw = LateGateway(obeys=False, wrapped=True, lamp=_OLD_LAMP)
    dev = await _run_silent_command(monkeypatch, gw)
    assert len(gw.sent) == 3
    assert len(gw.get_node_calls) == 4
    assert dev._verify_task is dev._expected_state is None
    assert "State verification failed" not in caplog.text
    if final == _TURN_ON:
        assert "Late state confirmation" in caplog.text
        assert "via gateway read-back" in caplog.text
    else:
        assert "State unconfirmed" in caplog.text
