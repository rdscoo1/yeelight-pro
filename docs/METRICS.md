# Command metrics

**English** | [Русский](METRICS_RU.md)

The `data.metrics` block of the standard Home Assistant diagnostics download shows how the gateway carries out commands. It exists to compare integration versions. There are no sensors for it and nothing is written to the Recorder.

## Taking a measurement

Measuring does not touch the lights: the download only reads counters from memory and sends nothing to the gateway.

1. Open **Settings** -> **Devices & services** -> **Yeelight Pro** and choose **Download diagnostics** in the gateway entry's menu. Save the file as `start.json`.
2. Use the home as usual. Do not reload the integration, restart Home Assistant or change the gateway options: that resets the counters.
3. At the end download a second file, `end.json`.
4. Compare them:

   ```bash
   python3 tools/compare_metrics.py start.json end.json
   ```

With two gateways, take a pair of files for each.

If `period_id` differs, the counters were reset in between and must not be subtracted. The script tells you so. To avoid losing the whole measurement, take an extra file once a day: any two snapshots with the same `period_id` form an interval.

The full file contains device names and ids. To share a result, send only the `metrics` block or the script's output.

## Fields

| Field | Meaning |
|-------|---------|
| `schema_version` | Format version. Only equal versions can be compared |
| `integration_version`, `mode`, `policy` | Version, command strategy, and its timeouts and limits. 1.5.5 has one mode, `baseline` |
| `gateway`, labels in `devices` | HMAC of the internal id, keyed by the config entry. Labels survive restarts and change if the gateway is removed and added again. `data.gateway.device_labels` maps labels to ids |
| `period_id`, `uptime_seconds` | Counter period and its length. Every start of the gateway client opens a new one |
| `reconnects` | Successful reconnects; the first connection is not counted |

### `control`: logical commands

A logical command is one Home Assistant action on one device, however many parameters and retries it takes. Reads, topology requests and keepalives are not commands.

`commands` = the sum of `outcomes` + `in_progress`. A command has one outcome, which never changes:

| Outcome | When |
|---------|------|
| `confirmed_report` | The last confirmation came from a device report |
| `confirmed_read` | The last confirmation came from a state read |
| `mismatch` | The final state read showed another value (`State verification failed` in the log) |
| `unconfirmed` | The command was answered, but nothing confirms its values |
| `superseded` | A newer command changed the same parameter before confirmation. Another channel of a panel does not supersede |
| `no_ack` | Written to the socket, no reply after all attempts |
| `not_sent` | No connection, nothing was written |
| `cancelled` | The call was cancelled or the integration stopped |
| `accepted`, `rejected` | A command whose state is not verified (scene, cover stop, `send_command`): answered, or answered with an error |

A parameter the device never reports (the fade time, for example) does not prevent confirmation of the others.

| Counter | Meaning |
|---------|---------|
| `acked`, `error_replies` | Commands that got a normal reply, or a reply with an error (an `error` field or `result: "error"`). Each command counts at most once |
| `confirmed_late` | Confirmed more than 8 seconds after the first write. The threshold is the same in every version |
| `confirmed_after_correction` | Confirmed after at least one correcting retry |
| `transport_retries` | Repeated writes because no reply came |
| `correction_retries` | Repeated writes because the state differed |
| `stale_acks_ignored` | A late reply did not overwrite newer entity state |

### `requests`: TCP traffic

`writes` counts messages handed to the socket and `timeouts` counts unanswered requests, both split into `control`, `read`, `keepalive` and `topology`. `write_errors` counts failed writes. `late_replies_ignored` counts replies that came after the timeout.

Control writes = first writes of commands + `transport_retries` + `correction_retries`.

### `latency`

Monotonic time from a command's first write to its confirmation, separately for `report` and `read`. `samples` is the sample size. `counts` holds the number of commands per `bounds_seconds` bucket; the last element is everything slower than 60 seconds.

For the p95 of an interval, subtract the start `counts` from the end `counts` and find the bucket that reaches 95% of the commands. Its upper bound is the p95 estimate. Never subtract or average ready-made percentiles.

### `devices`

The same counters by device label and operation: `power`, `brightness`, `color_temp`, `color`, `position`, `climate`, `scene`, `combined`, `other`. A `turn_on` with brightness counts as `brightness`. Up to 256 devices are kept; the rest share the `other` row. Scenes and commands to several nodes go to `gateway`.

## Retries per 100 commands

```text
retries per 100 commands = (Δtransport_retries + Δcorrection_retries) / Δcommands × 100
```

An example with **made-up numbers**: over the interval `commands` grew from 40 to 240, `transport_retries` from 1 to 2, `correction_retries` from 2 to 5. That is (1 + 3) / 200 × 100 = **2 retries per 100 commands**.

A sample export with made-up numbers is in the [Russian version](METRICS_RU.md#пример-выгрузки).

## Older counters

`data.gateway.statistics` and the diagnostics sensor attributes work as in 1.5.4. They are a poor basis for comparing versions:

| Field | What it really counts |
|-------|-----------------------|
| `messages_sent` | Every message to the gateway, including reads, topology and keepalives |
| `messages_received` | Every parsed message from the gateway |
| `commands_success` | Answered sends, corrections included. One command can add several; state confirmation is not required |
| `commands_failed` | Sends without a reply after all attempts. Superseded ones are not included |
| `commands_retried` | Scheduled transport retries, even if a newer command then cancelled the retry |
| `state_mismatches` | Mismatches that led to a correcting retry. The final error is not counted separately |
| `state_corrections` | Correcting retries the gateway answered |
| `keepalive_total`, `keepalive_success`, `keepalive_failed` | Completed link checks |
| `reconnect_count` | Same as `reconnects` |
| `success_rate` | `commands_success / (commands_success + commands_failed)`: the share of answered sends, not of executed commands |
| `uptime_seconds` | Time since the last start by the system clock |
