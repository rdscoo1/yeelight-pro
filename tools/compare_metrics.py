"""Compare two Yeelight Pro diagnostics exports taken within one counter period.

Usage: python3 tools/compare_metrics.py start.json end.json

Reads the files only. See docs/METRICS.md.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime

SAME_IN_BOTH = (
    "schema_version",
    "integration_version",
    "mode",
    "policy",
    "gateway",
    "gateway_type",
    "period_id",
)


def load_metrics(path: str) -> dict:
    """Return the metrics block of a Home Assistant diagnostics file."""
    with open(path, encoding="utf-8") as file:
        document = json.load(file)
    metrics = document.get("data", document).get("metrics")
    if not metrics:
        raise ValueError(f"{path}: no metrics block")
    return metrics


def difference(start, end):
    """Subtract counters recursively; a counter missing at the start was zero."""
    if isinstance(end, dict):
        return {
            key: difference((start or {}).get(key), value) for key, value in end.items()
        }
    if isinstance(end, list):
        return [b - a for a, b in zip(start or [0] * len(end), end, strict=True)]
    return end - (start or 0)


def percentile_bound(bounds: list, counts: list, share: float = 0.95) -> float | None:
    """Return the upper bound of the bucket holding the percentile.

    None without samples, infinity when it lies beyond the last bound.
    """
    total = sum(counts)
    if not total:
        return None
    seen = 0
    for bound, count in zip([*bounds, float("inf")], counts, strict=True):
        seen += count
        if seen >= share * total:
            return bound
    return None


def compare(start: dict, end: dict) -> dict:
    """Return the interval between two snapshots."""
    changed = [key for key in SAME_IN_BOTH if start.get(key) != end.get(key)]
    if start["latency"]["bounds_seconds"] != end["latency"]["bounds_seconds"]:
        changed.append("latency.bounds_seconds")
    if changed:
        raise ValueError(
            f"snapshots are not comparable, different: {', '.join(changed)}"
        )
    if end["uptime_seconds"] < start["uptime_seconds"]:
        raise ValueError("snapshots are in the wrong order")

    # A snapshot may catch commands half-way, so outcomes can include a few
    # commands started before the interval; in_progress shows how many.
    control = difference(start["control"], end["control"])
    commands = control["commands"]
    retries = {kind: control[f"{kind}_retries"] for kind in ("transport", "correction")}
    taken = [datetime.fromisoformat(s["snapshot_at"]) for s in (start, end)]
    bounds = end["latency"]["bounds_seconds"]
    latency = {}
    for source in ("report", "read"):
        counts = difference(
            start["latency"][source]["counts"], end["latency"][source]["counts"]
        )
        latency[source] = {
            "samples": sum(counts),
            "p95_at_most_seconds": percentile_bound(bounds, counts),
        }
    return {
        "hours": round((taken[1] - taken[0]).total_seconds() / 3600, 2),
        "in_progress": [start["control"]["in_progress"], end["control"]["in_progress"]],
        "commands": commands,
        "outcomes": control["outcomes"],
        "retries": retries,
        "retries_per_100_commands": {
            kind: round(count / commands * 100, 2) if commands else None
            for kind, count in {**retries, "all": sum(retries.values())}.items()
        },
        "confirmed_late": control["confirmed_late"],
        "confirmed_after_correction": control["confirmed_after_correction"],
        "latency": latency,
        "requests": difference(start["requests"], end["requests"]),
        "reconnects": end["reconnects"] - start["reconnects"],
    }


def main() -> int:
    """Run the command line."""
    if len(sys.argv) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        result = compare(*map(load_metrics, sys.argv[1:]))
    except (OSError, ValueError, KeyError) as exc:
        print(f"error: {exc!r}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
