"""Counters for control commands: one outcome per logical command, bounded memory.

The field reference and the measuring procedure are in docs/METRICS.md.
"""

from __future__ import annotations

import hashlib
import hmac
import time
import uuid
from bisect import bisect_left
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

SCHEMA_VERSION = 1
# Command strategy the numbers were measured under; later strategies get their own name.
MODE = "baseline"
# Fixed on purpose: "late" must mean the same in every version being compared,
# even if the verification timeout changes.
LATE_CONFIRMATION_SECONDS = 8.0
# Upper bounds in seconds, inclusive; one more bucket counts everything slower.
# Changing them breaks comparison with older snapshots: bump SCHEMA_VERSION.
LATENCY_BOUNDS = (
    0.1,
    0.25,
    0.5,
    0.75,
    1,
    1.5,
    2,
    2.5,
    3,
    4,
    5,
    6,
    8,
    10,
    12,
    15,
    20,
    30,
    45,
    60,
)
MAX_DEVICES = 256  # further devices share one 'other' row

SOURCES = ("report", "read")
REQUEST_KINDS = ("control", "read", "keepalive", "topology")
OUTCOMES = (
    "confirmed_report",
    "confirmed_read",
    "mismatch",
    "unconfirmed",
    "superseded",
    "no_ack",
    "not_sent",
    "cancelled",
    "accepted",
    "rejected",
)

_OPERATIONS = {
    "p": "power",
    "sp": "power",
    "blp": "power",
    "l": "brightness",
    "ct": "color_temp",
    "c": "color",
    "tp": "position",
    "acp": "climate",
    "actt": "climate",
    "acm": "climate",
    "acf": "climate",
}


def request_kind(method: str, params: Any = None) -> str:
    """Classify an outgoing request. Only 'control' requests change device state."""
    if "_set." in method:
        return "control"
    if method.endswith("_get.topology"):
        return "topology"
    if (
        method.endswith("_get.node")
        and isinstance(params, dict)
        and params.get("id") == 0
    ):
        return "keepalive"
    return "read"


def operation_of(keys) -> str:
    """Name the operation a `set` payload performs.

    Every turn_on carries power, so power only names a command that sets nothing else.
    """
    found = {
        _OPERATIONS.get(key.rsplit("-", 1)[-1], "other")
        for key in keys
        if key != "duration"
    }
    if len(found) > 1:
        found.discard("power")
    return found.pop() if len(found) == 1 else "combined" if found else "other"


@dataclass(eq=False)
class Command:
    """One logical command, however many writes it takes."""

    device: str | int
    operation: str
    remaining: dict[str, Any]  # values nothing has confirmed yet
    first_write_at: float | None = None
    confirmed_at: float | None = None
    source: str | None = None
    acked: bool = False
    error: bool = False
    corrected: bool = False
    outcome: str | None = None


@dataclass
class ControlMetrics:
    """Counters of one period. A new instance means a new period."""

    period_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    started_at: float = field(default_factory=time.monotonic)
    commands: int = 0
    acked: int = 0
    error_replies: int = 0
    confirmed_late: int = 0
    confirmed_after_correction: int = 0
    transport_retries: int = 0
    correction_retries: int = 0
    write_errors: int = 0
    late_replies_ignored: int = 0
    stale_acks_ignored: int = 0
    outcomes: Counter = field(default_factory=Counter)
    writes: Counter = field(default_factory=Counter)
    timeouts: Counter = field(default_factory=Counter)
    latency: dict[str, list[int]] = field(
        default_factory=lambda: {s: [0] * (len(LATENCY_BOUNDS) + 1) for s in SOURCES}
    )
    _open: dict[str | int, list[Command]] = field(default_factory=dict)
    _devices: dict[str | int, dict[str, Counter]] = field(default_factory=dict)

    @property
    def uptime(self) -> float:
        """Return the length of the period in seconds."""
        return time.monotonic() - self.started_at

    def begin(
        self, device: str | int, params: dict[str, Any], operation: str | None = None
    ) -> Command:
        """Start a logical command; it supersedes open ones that set the same keys."""
        for older in self._open_commands(device):
            if older.remaining.keys() & params.keys():
                self.finish(older, "superseded")
        command = Command(device, operation or operation_of(params), dict(params))
        self._open.setdefault(device, []).append(command)
        self.commands += 1
        self._row(command)["commands"] += 1
        return command

    def begin_raw(self, request: dict[str, Any]) -> Command:
        """Start a command nobody verifies: a scene or a raw service call."""
        if request.get("scenes"):
            return self.begin("gateway", {}, "scene")
        nodes = [n for n in request.get("nodes") or () if isinstance(n, dict)]
        if len(nodes) == 1 and "id" in nodes[0]:
            params = nodes[0].get("set")
            return self.begin(
                nodes[0]["id"], params if isinstance(params, dict) else {}
            )
        return self.begin("gateway", {})

    def wrote(
        self, command: Command | None, at: float, *, retry: bool, correction: bool
    ) -> None:
        """Count a control write: the first of a command, a transport retry or a correction."""
        if command and command.first_write_at is None:
            command.first_write_at = at
        counter = (
            "transport_retries"
            if retry
            else "correction_retries"
            if correction
            else None
        )
        if counter:
            setattr(self, counter, getattr(self, counter) + 1)
            if command:
                self._row(command)[counter] += 1

    def replied(self, command: Command, reply: dict[str, Any]) -> None:
        """Note the gateway's answer, once per command and kind."""
        if reply.get("error") or reply.get("result") == "error":
            if not command.error:
                command.error = True
                self.error_replies += 1
        elif not command.acked:
            command.acked = True
            self.acked += 1

    def observe(self, device: str | int, params: dict[str, Any], source: str) -> None:
        """Confirm open commands whose values the device now shows."""
        now = time.monotonic()
        for command in self._open_commands(device):
            if command.first_write_at is None:
                continue  # seen before the command went out: not its effect
            matched = [
                k
                for k, v in command.remaining.items()
                if k in params and params[k] == v
            ]
            if not matched:
                continue
            for key in matched:
                del command.remaining[key]
            command.confirmed_at, command.source = now, source
            if not command.remaining:
                self._confirm(command)

    def correcting(self, device: str | int, keys) -> Command | None:
        """Mark the open commands a correction resends; return the one to charge."""
        owners = [
            c for c in self._open_commands(device) if c.remaining.keys() & set(keys)
        ]
        for command in owners:
            command.corrected = True
        return owners[-1] if owners else None

    def settle(
        self,
        device: str | int,
        *,
        verified: bool = False,
        actual: dict[str, Any] | None = None,
    ) -> None:
        """Verification is over: close the device's answered commands.

        `verified`: nothing contradicts them, so one confirmed key is enough (some
        keys, like the fade time, are never reported). `actual`: the final read-back.
        """
        for command in self._open_commands(device):
            if not (command.acked or command.error):
                continue  # still in flight; its own send closes it
            if any(
                k in command.remaining and v != command.remaining[k]
                for k, v in (actual or {}).items()
            ):
                self.finish(command, "mismatch")
            elif verified and command.confirmed_at is not None:
                self._confirm(command)
            else:
                self.finish(command, "unconfirmed")

    def unanswered(self, command: Command) -> None:
        """Close a command whose send gave up."""
        self.finish(command, "not_sent" if command.first_write_at is None else "no_ack")

    def finish(self, command: Command, outcome: str) -> None:
        """Record the outcome. The first one wins."""
        if command.outcome:
            return
        command.outcome = outcome
        self.outcomes[outcome] += 1
        self._row(command)[outcome] += 1
        siblings = self._open.get(command.device, [])
        if command in siblings:
            siblings.remove(command)
        if not siblings:
            self._open.pop(command.device, None)

    def cancel_open(self) -> None:
        """Close everything still open: the gateway client is stopping."""
        for device in list(self._open):
            for command in self._open_commands(device):
                self.finish(command, "cancelled")

    def snapshot(self, label: Callable[[str | int], str]) -> dict[str, Any]:
        """Export the counters; `label` turns a device id into an anonymous label."""
        return {
            "control": {
                "commands": self.commands,
                "in_progress": sum(map(len, self._open.values())),
                "outcomes": {name: self.outcomes[name] for name in OUTCOMES},
                "acked": self.acked,
                "error_replies": self.error_replies,
                "confirmed_late": self.confirmed_late,
                "confirmed_after_correction": self.confirmed_after_correction,
                "transport_retries": self.transport_retries,
                "correction_retries": self.correction_retries,
                "stale_acks_ignored": self.stale_acks_ignored,
            },
            "requests": {
                "writes": {kind: self.writes[kind] for kind in REQUEST_KINDS},
                "timeouts": {kind: self.timeouts[kind] for kind in REQUEST_KINDS},
                "write_errors": self.write_errors,
                "late_replies_ignored": self.late_replies_ignored,
            },
            "latency": {
                "measured": "first_write_to_confirmation",
                "late_after_seconds": LATE_CONFIRMATION_SECONDS,
                "bounds_seconds": list(LATENCY_BOUNDS),
                **{
                    source: {"samples": sum(counts), "counts": list(counts)}
                    for source, counts in self.latency.items()
                },
            },
            "devices": {
                device if device in ("gateway", "other") else label(device): {
                    operation: dict(row) for operation, row in rows.items()
                }
                for device, rows in self._devices.items()
            },
        }

    def _open_commands(self, device: str | int) -> list[Command]:
        """Return a copy: finishing a command edits the list."""
        return list(self._open.get(device, ()))

    def _confirm(self, command: Command) -> None:
        elapsed = command.confirmed_at - command.first_write_at
        self.latency[command.source][bisect_left(LATENCY_BOUNDS, elapsed)] += 1
        row = self._row(command)
        if elapsed > LATE_CONFIRMATION_SECONDS:
            self.confirmed_late += 1
            row["confirmed_late"] += 1
        if command.corrected:
            self.confirmed_after_correction += 1
        self.finish(command, f"confirmed_{command.source}")

    def _row(self, command: Command) -> Counter:
        device = command.device
        if device not in self._devices and len(self._devices) >= MAX_DEVICES:
            device = "other"
        return self._devices.setdefault(device, {}).setdefault(
            command.operation, Counter()
        )


def metrics_of(gateway: Any) -> ControlMetrics:
    """Return the gateway's metrics, or a throwaway once the device lost its gateway."""
    return getattr(getattr(gateway, "stats", None), "control", None) or ControlMetrics()


def anonymous_label(entry_id: str, device: str | int) -> str:
    """Return a label that survives restarts and does not reveal the device id."""
    return hmac.new(
        entry_id.encode(), str(device).encode(), hashlib.sha256
    ).hexdigest()[:12]
