"""Control metrics on the real gateway client, driven by a virtual clock."""

import asyncio
import json
import runpy
import time
from pathlib import Path

import pytest

from custom_components.yeelight_pro.core.device import (
    DeviceType,
    GatewayDevice,
    LightDevice,
    NodeType,
    SwitchPanelDevice,
)
from custom_components.yeelight_pro.core.gateway import MSG_SPLIT, ProGateway
from custom_components.yeelight_pro.core.metrics import (
    LATENCY_BOUNDS,
    MAX_DEVICES,
    ControlMetrics,
    anonymous_label,
    operation_of,
    request_kind,
)

ROOT = Path(__file__).parents[3]
OK = {"result": "ok"}


class Clock:
    """Virtual time for the loop and time.monotonic: timeouts cost no real seconds."""

    def __init__(self, monkeypatch):
        self.loop = asyncio.get_running_loop()
        self.now = self.loop.time()
        monkeypatch.setattr(self.loop, "time", lambda: self.now)
        monkeypatch.setattr(time, "monotonic", lambda: self.now)

    async def advance(self, seconds):
        end = self.now + seconds
        while True:
            for _ in range(20):
                await asyncio.sleep(0)
            due = min(
                (h.when() for h in self.loop._scheduled if not h.cancelled()),
                default=end + 1,
            )
            if due > end:
                break
            self.now = max(self.now, due)
        self.now = end


class Writer:
    def __init__(self):
        self.sent = []
        self.fail = False

    def write(self, raw):
        self.sent.append(json.loads(raw.removesuffix(MSG_SPLIT)))

    async def drain(self):
        if self.fail:
            raise ConnectionResetError

    def close(self):
        pass

    async def wait_closed(self):
        pass


class Rig:
    """A connected gateway client; the test plays the gateway."""

    def __init__(self, clock):
        self.clock = clock
        self.gateway = ProGateway("gw", timeout=5)
        self.gateway.writer = self.writer = Writer()
        self.tasks = []

    @property
    def metrics(self):
        return self.gateway.stats.control

    @property
    def sent(self):
        return self.writer.sent

    def lamp(self, device_id=1):
        return self._attach(
            LightDevice(
                {
                    "id": device_id,
                    "nt": NodeType.MESH,
                    "n": "Lamp",
                    "type": DeviceType.LIGHT_WITH_COLOR_TEMP,
                }
            )
        )

    def panel(self):
        panel = SwitchPanelDevice(
            {
                "id": 2,
                "nt": NodeType.MESH,
                "type": DeviceType.SWITCH_PANEL,
                "n": "Panel",
            }
        )
        panel.prop = {"params": {"1-sp": False, "2-sp": False}}
        return self._attach(panel)

    def _attach(self, device):
        device.entities = dict.fromkeys(())
        device.setup_entities = self._no_entities
        self.gateway.devices[device.id] = device
        device.gateways.append(self.gateway)
        return device

    @staticmethod
    async def _no_entities():
        return None

    async def start(self, coro):
        task = asyncio.create_task(coro)
        self.tasks.append(task)
        await self.clock.advance(0)
        return task

    async def reply(self, index, body=OK):
        await self.gateway.on_message(
            json.dumps({"id": self.sent[index]["id"], **body}).encode()
        )
        await self.clock.advance(0)

    async def report(self, device, **params):
        await self.clock.advance(0.1)  # a report never shares an instant with the write
        params = {k.replace("sp", "-sp").lstrip("_"): v for k, v in params.items()}
        await self.gateway.on_message(
            json.dumps(
                {
                    "id": 5,
                    "method": "gateway_post.prop",
                    "nodes": [{"id": device.id, "params": params}],
                }
            ).encode()
        )
        await self.clock.advance(0)

    def check(self, **outcomes):
        """One outcome per command, and every control write accounted for."""
        control = self.metrics.snapshot(str)["control"]
        assert {k: v for k, v in control["outcomes"].items() if v} == outcomes
        assert control["commands"] == sum(outcomes.values()) + control["in_progress"]
        rows = self.metrics.snapshot(str)["devices"].values()
        assert (
            sum(op["commands"] for row in rows for op in row.values())
            == control["commands"]
        )
        return control


@pytest.fixture
async def rig(monkeypatch):
    rig = Rig(Clock(monkeypatch))
    yield rig
    for task in rig.tasks:
        task.cancel()
    await asyncio.gather(*rig.tasks, return_exceptions=True)
    await rig.gateway.stop()
    assert rig.metrics.snapshot(str)["control"]["in_progress"] == 0


def bucket(counts):
    """Return the upper bound of the only sample."""
    assert sum(counts) == 1
    return [*LATENCY_BOUNDS, None][counts.index(1)]


async def test_report_before_the_ack_confirms_once(rig):
    lamp = rig.lamp()
    task = await rig.start(lamp.set_prop(set={"p": True, "l": 50}))
    await rig.clock.advance(1.2)
    await rig.report(lamp, p=True)
    rig.check()  # one of two values: still open
    await rig.report(lamp, l=50)
    await rig.reply(0)
    assert await task
    await rig.report(lamp, p=True, l=50)

    control = rig.check(confirmed_report=1)
    assert control["acked"] == 1
    assert bucket(rig.metrics.latency["report"]) == 1.5
    assert rig.metrics.writes == {"control": 1}


async def test_transport_retry_is_one_command_and_its_late_reply_is_ignored(rig):
    lamp = rig.lamp()
    task = await rig.start(lamp.set_prop(set={"p": True}))
    await rig.clock.advance(5.5)  # ACK timeout, then the backoff
    assert len(rig.sent) == 2
    await rig.reply(0)  # nobody waits for this one any more
    assert not task.done()
    await rig.reply(1)
    assert await task
    await rig.report(lamp, p=True)

    control = rig.check(confirmed_report=1)
    assert (control["transport_retries"], control["correction_retries"]) == (1, 0)
    assert rig.metrics.writes["control"] == 2
    assert rig.metrics.timeouts["control"] == 1
    assert rig.metrics.late_replies_ignored == 1
    assert bucket(rig.metrics.latency["report"]) == 6  # counted from the first write


async def test_correction_belongs_to_the_command_it_repeats(rig):
    lamp = rig.lamp()
    task = await rig.start(lamp.set_prop(set={"p": True, "l": 50}))
    await rig.reply(0)
    await task
    await rig.report(lamp, p=True, l=10)
    await rig.clock.advance(8)
    assert rig.sent[1]["nodes"][0]["set"] == {"l": 50}
    assert "correction" not in rig.sent[1] and "command" not in rig.sent[1]
    await rig.reply(1)
    await rig.clock.advance(1)
    await rig.report(lamp, l=50)

    control = rig.check(confirmed_report=1)
    assert (control["transport_retries"], control["correction_retries"]) == (0, 1)
    assert control["confirmed_late"] == control["confirmed_after_correction"] == 1
    assert rig.metrics.writes["control"] == 2
    assert bucket(rig.metrics.latency["report"]) == 10


@pytest.mark.parametrize(
    "body",
    [
        {"nodes": [{"id": 1, "params": {"p": True}}]},
        {"nodes": [{"id": 1, "prop": {"params": {"p": True}}}]},
        {"method": "gateway_post.prop", "nodes": [{"id": 1, "params": {"p": True}}]},
    ],
)
async def test_read_back_is_told_apart_from_a_report(rig, body):
    lamp = rig.lamp()
    task = await rig.start(lamp.set_prop(set={"p": True}))
    await rig.reply(0)
    await task
    await rig.clock.advance(8)
    assert rig.sent[1]["method"] == "gateway_get.node"
    await rig.reply(1, body)

    control = rig.check(confirmed_read=1)
    assert control["commands"] == 1  # reading is not commanding
    assert rig.metrics.writes == {"control": 1, "read": 1}
    assert sum(rig.metrics.latency["report"]) == 0


async def test_read_timeout_leaves_the_command_unconfirmed(rig):
    lamp = rig.lamp()
    task = await rig.start(lamp.set_prop(set={"p": True}))
    await rig.reply(0)
    await task
    await rig.clock.advance(14)

    rig.check(unconfirmed=1)
    assert rig.metrics.timeouts == {"read": 1}


async def test_persistent_mismatch_is_one_outcome(rig):
    lamp = rig.lamp()
    task = await rig.start(lamp.set_prop(set={"p": True}))
    await rig.reply(0)
    await task
    for correction in (1, 2):
        await rig.report(lamp, p=False)
        await rig.clock.advance(8)
        await rig.reply(correction)
    await rig.report(lamp, p=False)
    await rig.clock.advance(18)
    await rig.reply(3, {"nodes": [{"id": 1, "params": {"p": False}}]})

    control = rig.check(mismatch=1)
    assert control["correction_retries"] == 2
    assert rig.metrics.writes == {"control": 3, "read": 1}
    await rig.report(lamp, p=True)  # too late to change the outcome
    rig.check(mismatch=1)


async def test_key_the_device_never_reports_does_not_inflate_latency(rig):
    lamp = rig.lamp()
    task = await rig.start(lamp.set_prop(set={"p": True, "duration": 500}))
    await rig.reply(0)
    await task
    await rig.clock.advance(0.8)
    await rig.report(lamp, p=True)
    await rig.clock.advance(10)

    control = rig.check(confirmed_report=1)
    assert bucket(rig.metrics.latency["report"]) == 1
    assert control["confirmed_late"] == 0


async def test_newer_command_supersedes_only_the_same_channel(rig):
    panel = rig.panel()
    tasks = [
        await rig.start(panel.set_prop(set={"1-sp": True})),
        await rig.start(panel.set_prop(set={"2-sp": True})),
        await rig.start(panel.set_prop(set={"1-sp": False})),
    ]
    rig.check(superseded=1)
    for index in (2, 1, 0):
        await rig.reply(index)
    await asyncio.gather(*tasks)
    await rig.report(panel, _2sp=True)
    rig.check(superseded=1, confirmed_report=1)
    await rig.report(panel, _1sp=False)
    rig.check(superseded=1, confirmed_report=2)


async def test_no_ack_and_no_connection(rig):
    lamp = rig.lamp()
    task = await rig.start(lamp.set_prop(set={"p": True}))
    await rig.clock.advance(60)  # silence also makes the client drop the link
    assert not await task
    rig.check(no_ack=1)

    task = await rig.start(lamp.set_prop(set={"p": True}))
    await rig.clock.advance(60)
    assert not await task
    rig.check(no_ack=1, not_sent=1)


async def test_failed_command_does_not_leave_another_channel_open(rig):
    panel = rig.panel()
    first = await rig.start(panel.set_prop(set={"1-sp": True}))
    second = await rig.start(panel.set_prop(set={"2-sp": True}))
    await rig.reply(0)
    await first
    await rig.clock.advance(60)
    assert not await second
    control = rig.check(unconfirmed=1, no_ack=1)
    assert control["in_progress"] == 0


async def test_write_error_and_cancellation(rig):
    lamp = rig.lamp()
    task = await rig.start(lamp.set_prop(set={"p": True}))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    rig.check(cancelled=1)

    rig.writer.fail = True
    task = await rig.start(lamp.set_prop(set={"p": True}))
    await rig.clock.advance(60)
    assert not await task
    assert rig.metrics.write_errors == 1


async def test_stop_closes_open_commands_and_start_opens_a_new_period(rig, monkeypatch):
    lamp = rig.lamp()
    task = await rig.start(lamp.set_prop(set={"p": True}))
    await rig.reply(0)
    await task
    old = rig.metrics
    await rig.gateway.stop()
    rig.check(cancelled=1)

    async def idle(self):
        self._connected.set()

    monkeypatch.setattr(ProGateway, "run_forever", idle)
    await rig.gateway.start()
    assert rig.metrics.period_id != old.period_id
    assert rig.metrics.commands == 0


async def test_scenes_are_accepted_not_verified(rig):
    scenes = GatewayDevice(rig.gateway)
    scenes.gateways.append(rig.gateway)
    task = await rig.start(scenes.activate_scene(9))
    await rig.reply(0)
    await task
    task = await rig.start(scenes.activate_scene(9))
    await rig.reply(1, {"error": {"code": -1}})
    await task

    control = rig.check(accepted=1, rejected=1)
    assert (control["acked"], control["error_replies"]) == (1, 1)
    assert set(rig.metrics.snapshot(str)["devices"]) == {"gateway"}


async def test_keepalive_and_topology_are_not_commands(rig):
    for coro in (
        rig.gateway._send_internal("gateway_get.node", params={"id": 0}),
        rig.gateway.topology(wait_result=False),
        rig.gateway.get_node(7, wait_result=False),
    ):
        await rig.start(coro)
    rig.check()
    assert rig.metrics.writes == {"keepalive": 1, "topology": 1, "read": 1}


def test_report_seen_before_the_write_confirms_nothing():
    metrics = ControlMetrics()
    command = metrics.begin(1, {"p": True})
    metrics.observe(1, {"p": True}, "report")
    assert command.outcome is None


def test_memory_is_bounded():
    metrics = ControlMetrics()
    for index in range(MAX_DEVICES * 3):
        for level in range(3):
            command = metrics.begin(index, {"l": level})
            metrics.wrote(command, time.monotonic(), retry=False, correction=False)
        metrics.observe(index, {"l": 2}, "report")
    snapshot = metrics.snapshot(str)
    assert len(snapshot["devices"]) == MAX_DEVICES + 1
    assert snapshot["devices"]["other"]["brightness"]["commands"] == MAX_DEVICES * 2 * 3
    assert snapshot["control"]["in_progress"] == 0
    assert snapshot["control"]["commands"] == MAX_DEVICES * 3 * 3
    assert len(snapshot["latency"]["report"]["counts"]) == len(LATENCY_BOUNDS) + 1


@pytest.mark.parametrize(
    ("keys", "operation"),
    [
        (["p"], "power"),
        (["3-sp"], "power"),
        (["p", "l", "duration"], "brightness"),
        (["p", "ct"], "color_temp"),
        (["l", "ct"], "combined"),
        (["1-actt"], "climate"),
        (["duration"], "other"),
        (["zz"], "other"),
    ],
)
def test_operation_names(keys, operation):
    assert operation_of(keys) == operation


def test_request_kinds():
    assert request_kind("device_set.prop") == "control"
    assert request_kind("gateway_get.node", {"id": 0}) == "keepalive"
    assert request_kind("gateway_get.node", {"id": 3}) == "read"


def test_labels_are_stable_and_differ_between_entries():
    assert anonymous_label("entry", 100) == anonymous_label("entry", 100)
    assert anonymous_label("entry", 100) != anonymous_label("other", 100)
    assert "100" != anonymous_label("entry", 100)


def test_compare_tool_uses_the_interval_not_the_totals():
    tool = runpy.run_path(str(ROOT / "tools/compare_metrics.py"))

    def snapshot(metrics, at, uptime):
        return {
            "schema_version": 1,
            "period_id": metrics.period_id,
            "snapshot_at": at,
            "uptime_seconds": uptime,
            "reconnects": 0,
            **metrics.snapshot(str),
        }

    def confirm(metrics, seconds, count):
        slot = LATENCY_BOUNDS.index(seconds)
        metrics.latency["report"][slot] += count
        metrics.commands += count
        metrics.outcomes["confirmed_report"] += count

    metrics = ControlMetrics()
    confirm(metrics, 30, 100)  # slow history that must not leak into the interval
    metrics.correction_retries = 50
    start = snapshot(metrics, "2026-01-01T00:00:00+00:00", 10)
    confirm(metrics, 1, 190)
    confirm(metrics, 5, 10)
    metrics.correction_retries += 3
    metrics.transport_retries += 1
    end = snapshot(metrics, "2026-01-04T00:00:00+00:00", 20)

    result = tool["compare"](start, end)
    assert result["hours"] == 72
    assert result["commands"] == 200
    assert result["retries_per_100_commands"] == {
        "transport": 0.5,
        "correction": 1.5,
        "all": 2.0,
    }
    assert result["latency"]["report"] == {"samples": 200, "p95_at_most_seconds": 1}
    assert result["latency"]["read"] == {"samples": 0, "p95_at_most_seconds": None}
    with pytest.raises(ValueError, match="period_id"):
        tool["compare"](start, {**end, "period_id": "reset"})
