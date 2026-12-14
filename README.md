<h1 align="center">Thermal Key</h1>

<p align="center">
  <strong>Local-first miner control for Avalon and Bitaxe</strong><br>
  Monitor, automate, and manage fleets without vendor apps or cloud logins.
</p>

<p align="center">
  <a href="#quick-start"><img src="https://img.shields.io/badge/Quick_Start-blue?style=flat-square" alt="Quick Start"></a>
  <a href="#command-highlights"><img src="https://img.shields.io/badge/Commands-2563eb?style=flat-square" alt="Commands"></a>
  <img src="https://img.shields.io/badge/python-3.8+-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.8+">
  <img src="https://img.shields.io/badge/license-MIT-yellow?style=flat-square" alt="MIT License">
  <img src="https://img.shields.io/badge/platform-linux%20%7C%20macos%20%7C%20windows-lightgrey?style=flat-square" alt="Platform">
  <a href="https://x.com/marsmensch"><img src="https://img.shields.io/badge/X-@marsmensch-000000?style=flat-square&logo=x&logoColor=white" alt="X: @marsmensch"></a>
  <a href="https://github.com/mars-llm/thermal-key"><img src="https://img.shields.io/github/stars/mars-llm/thermal-key?style=flat-square&logo=github" alt="GitHub stars"></a>
  <a href="https://mars-llm.github.io/thermal-key/"><img src="https://img.shields.io/badge/Homepage-thermal--key-2563eb?style=flat-square" alt="Homepage"></a>
</p>

<p align="center">
  <img src="docs/img/thermal-key.png" alt="Thermal Key" width="640">
</p>

---

## What Thermal Key does

- Real-time status: hashrate, temperature, fan, power, uptime
- Fleet control: run the same command across many IPs in parallel
- Miner controls: reboot, fan, mode, frequency, pool switching
- Web UI auth tools: create auth cookies and retrieve hashes
- Raw CGMiner access when you need full control

## Why local-first

<table>
<tr>
<td width="50%">

### Vendor app
- Cloud account required
- Phone only
- One device at a time
- No scripting
- Locked out? Contact support

</td>
<td width="50%">

### Thermal Key
- 100% local
- Any terminal, any platform
- Fleet management built-in
- Automate everything
- Recover access yourself

</td>
</tr>
</table>

> Safety note: miners can overheat or be damaged by wrong settings. Use conservative limits and monitor temperatures.

## Supported hardware

- Avalon Mini 3
- Avalon Nano 3S
- Avalon Q
- Bitaxe with AxeOS (telemetry; pause/resume on the verified firmware below)

## Quick start

You need Python 3.8+ and the miner IP address.

```bash
git clone https://github.com/mars-llm/thermal-key.git
cd thermal-key

python3 -m thermal_key avalon -H IP status
python3 -m thermal_key avalon -H IP watch
```

Replace `IP` with your miner's address. To install the `thermal-key` command
in a Python virtual environment, activate it and run `python3 -m pip install .` from the
checkout. `python3 -m thermal_key` runs the same CLI without installation.
Existing script entry points and Python imports remain supported.

## Screenshots

<p align="center">
  <img src="docs/img/console.png" alt="Thermal Key CLI status output" width="820">
</p>

## Command highlights

| Category | Commands | Notes |
| --- | --- | --- |
| Status | `thermal-key avalon -H IP status` | Full device status |
| Live view | `thermal-key avalon -H IP watch` | Real-time monitoring |
| Pools | `thermal-key avalon -H IP pools` | List pool configuration |
| Fan | `thermal-key avalon -H IP fan 80` | 15-100 or `auto` |
| Mode | `thermal-key avalon -H IP mode 1` | Q: 0=Eco, 1=Standard, 2=Super; Mini 3: 0=Heater, 1=Mining, 2=Night |
| Frequency | `thermal-key avalon -H IP freq 500` | MHz setting |
| Mode + level | `thermal-key avalon -H IP work-mode-level 1 2` | Avalon Q combined control |
| Voltage | `thermal-key avalon -H IP voltage 2250` | Avalon Q PSU voltage (2150-2600 mV) |
| Solo flag | `thermal-key avalon -H IP solo on` | Avalon Q solo-allowed toggle |
| Loop | `thermal-key avalon -H IP loop` | Avalon Q loop readout |
| Timezone | `thermal-key avalon -H IP timezone` | Avalon Q firmware timezone |
| Q runtime info | `thermal-key avalon -H IP qinfo` | Avalon Q work mode, loop, and PSU info |
| Pool switch | `thermal-key avalon -H IP switchpool 0` | Activate pool index |
| Auth | `thermal-key avalon -H IP auth` | Local SecretSpec keyring; reports acknowledgement only |
| Recovery | `thermal-key avalon -H IP getauth` | Retrieve auth hash |
| Raw API | `thermal-key avalon -H IP raw COMMAND` | CGMiner API passthrough |

## Nano 3S settings

The Nano 3S command compares the device's advertised options with the
[published Canaan reference](https://github.com/Canaan-Creative/Avalon_Nano3s/tree/04c84d312a4e38c1efa437b086bbcb297749e77a).
Both of these commands only read:

```bash
thermal-key nano3s --host IP capabilities
thermal-key nano3s --host IP settings
```

`settings` distinguishes the active work profile (Low, Medium or High) from the
operating state and reports the measured ASIC maximum temperature, work level,
display status, and lighting settings when the firmware supplies them. The
reference supports reporting Standby but does not expose a documented
standby or wake command over CGMiner or the web interface. Low still mines.

To apply a setting, copy the exact firmware version reported by
`capabilities` and explicitly opt in:

```bash
thermal-key nano3s --host IP set --firmware FIRMWARE --apply work-mode Low
thermal-key nano3s --host IP set --firmware FIRMWARE --apply led-mode dark
```

| Setting | Values |
| --- | --- |
| `work-mode` | `Low`, `Medium`, or `High` |
| `work-level` | `LEVEL`, within the limits enforced by the firmware for the active profile |
| `work-mode-level` | `MODE LEVEL`, subject to the firmware's combined-mode and level limits |
| `fan` | `auto` or 15-100 percent |
| `led-mode` | `day` or `dark` |
| `day-led` | `EFFECT BRIGHTNESS TEMPERATURE RED GREEN BLUE`; effect 0-5, brightness and the raw temperature field 0-100, RGB channels 0-255; requires day mode |
| `night-lamp` | `on DURATION` or `off DURATION`; raw firmware duration 0-65535; requires dark mode |
| `filter-clean` | No arguments; acknowledge physical filter maintenance |

The CLI checks model, firmware, and advertised support before writing. It
confirms profile and day LED changes by readback. Fan, night lamp, and filter
maintenance report acknowledgement separately when there is no verified
configuration readback. Uncertain writes are not retried. Use
`capabilities` to see which options are read-only, vendor-managed, or
reported by the device but not mapped by Thermal Key. In particular, factory
and account operations, undocumented display selectors, signed wallpaper
uploads, and low-level voltage and clock tuning are not part of this typed
settings interface.

## JSON telemetry

`thermal-key telemetry --backend avalon-q --host IP` reads one Avalon Q snapshot using
`version`, `litestats`, and `summary`. The JSON schema includes firmware/API
versions, hash rate in TH/s, uptime in minutes, work mode, operating state,
temperatures, four fan speeds, fan percentage, Wi-Fi signal, pool latency,
and share/error counters.
Unavailable optional measurements are `null`; a failed required response exits
with code 1. Each request has a configurable timeout and is sent once.
This command does not change device settings.

### Bitaxe (AxeOS)

```bash
thermal-key telemetry --backend bitaxe --host IP
thermal-key bitaxe --host IP pause --apply
thermal-key bitaxe --host IP resume --apply
```

Use the miner's private IPv4 address on a trusted LAN. The client reads
`GET /api/system/info` for hashrate in TH/s, ASIC and voltage regulator
temperatures, power, fan speeds, and the pause flag. Missing fields are `null`.
`selected_pool_host` is based on the reported primary/fallback selection; it
does not prove a live pool connection. Raw status, worker names, and passwords
are not included. Other AxeOS-derived firmware may provide compatible telemetry
without supporting control.

Pause/resume is source-verified against the
[AxeOS v2.15.4 API](https://github.com/bitaxeorg/ESP-Miner/blob/v2.15.4/main/http_server/openapi.yaml)
and tested offline. Writes require that exact reported version, a readable
pause flag, and `--apply`. Resume also requires a valid ASIC temperature and
inactive firmware overheat protection. Thermal Key sends no write if the
desired flag is already set. Otherwise it sends one POST and checks the flag
with a new GET. Exit code `0` means confirmed or already set, `1` means failed
or unconfirmed (read status before retrying), and `2` means invalid usage.

The flag is not proof of zero noise, zero power, or productive mining. It is
not persistent across a reboot. Keep the firmware's thermal protection and
recheck the pause schedule after a restart. Thermal Key does not change clocks,
voltage, fans, or pools on Bitaxe. Python integrations can use
`thermal_key.bitaxe.BitaxeClient.read_snapshot()` and `set_paused(bool)`.

### Mujina telemetry (beta)

`thermal-key telemetry --backend mujina` reads one JSON snapshot from Mujina's
[`GET /api/v0/miner` endpoint](https://github.com/256foundation/mujina/blob/4444484cfba8fbd03cfb371b75a79a2c4ccc1611/docs/api.md)
on localhost, port 7785. Override the port with
`--port`, or use `--host` with a private IP only on a trusted network.
Mujina's v0 API has no authentication; keep it off untrusted networks.

The snapshot reports hash rate, uptime, pause state, submitted shares and
per-board fan, temperature and power readings. Submitted shares aren't
accepted shares, and missing readings are `null`. This client neither sends
control commands nor reports pool URLs or board serial numbers. It exits
with code 1 if there is no valid snapshot. Fleet Guardian currently monitors
Avalon devices only.

## Reliability and safety flags

Use these flags before the `thermal-key avalon` subcommand, for example
`thermal-key avalon --retries 2 -H IP status`:

- `--retries 2` retry transient network failures for read-only/idempotent probes
- `--backoff-ms 200` initial retry backoff in milliseconds
- `--jitter-pct 20` randomize retry delay
- `--log-jsonl PATH` append structured run events (schema version `1`)
- `--show-secrets` show full recovery values (redacted by default; unavailable for SecretSpec auth)

For mutating multi-host commands, Thermal Key runs a `version` preflight by default and skips hosts that do not respond successfully. This checks connectivity, not whether a setting is safe or supported.
Use `--no-preflight` to disable this behavior.
Thermal Key attempts each mutating command only once per target, regardless of `--retries`. If the CLI reports `command not sent`, transmission never started. If it reports `command outcome unknown`, the miner may already have acted: check its state before trying again. A success reply is the miner's acknowledgement, not an independent check of the setting.

Repeated host entries are executed only once.
Exit code `1` means at least one target failed, was skipped by preflight, or returned no status metrics.
Health warnings alone do not change the exit code.

On Avalon Q and Mini 3, `OK` refers to the operational checks: hashrate,
reject rate, hardware errors, temperature, cooling and pool latency. Missing
required readings give `UNKNOWN` unless a warning or critical condition is
already observed. Unavailable Wi-Fi signal and unverified network failure
counts remain unassessed, not healthy measurements. The Mini 3 does not need
a separate fan-error field. In Night mode, 0 RPM at a reported 0% drive is
not itself a fault, but does not verify the fan. A stopped fan under nonzero
drive is critical. Health JSONL and Guardian expose `assessment_scope`,
`missing_metrics`, and `unassessed_metrics`; there is no numeric score when
any check is missing or unassessed.

Hashrate drift needs a baseline. `watch` shows `calibrating` while learning from at least three positive samples, then `tracking`. If a previously reported mode or level disappears, it shows `uncertain` and neither learns from nor compares that sample. Tracking resumes when the same settings return; a changed setting or detected reboot requires fresh samples. A single `status` reading does not assess drift.

## Fleet Guardian

```bash
thermal-key guardian --host 192.0.2.10 --host 192.0.2.11
```

Guardian queries each Avalon miner without changing its settings. It prints a
JSON line for each target at startup and when that target's state changes.
Missing telemetry cannot produce an `OK` result, and a miner that stays
unavailable does not generate repeated messages. Targets are numbered in input
order; the output omits IP addresses and device identifiers.
Use `--once` to take one reading per target; it exits with code 1 if any
target has no current snapshot.

Python integrations can keep one `GuardianMonitor` per target. Pass an existing
Avalon Q snapshot to `observe_telemetry(snapshot)`, or pass a
`GuardianMiner.read_snapshot()` result to `observe(*reading)`. Neither monitor
method makes a device request. Use `observe("paused")` when polling is disabled
and `observe("unavailable")` after a failed read. `snapshot()` returns the latest
state even if there has been no transition; check its `observed_at` for freshness.
Health can be `UNKNOWN` while the miner is reachable if an operational
measurement is missing. Alerts should not be cleared using a missing or
unassessed signal.
Async consumers should pass the request's UTC start time as `started_at`.
This lets Guardian reject work that started before the target went unavailable
or was paused. `guardian.ISSUE_METRICS` maps issue codes to the corresponding
coverage fields for deciding when to clear an alert.

### Firmware diagnostics

In the [Canaan Nano 3S reference firmware](https://github.com/Canaan-Creative/Avalon_Nano3s/tree/04c84d312a4e38c1efa437b086bbcb297749e77a),
`NETFAIL` is a four-entry ring of pool disconnect/reconnect timestamps. `PFCnt`
counts disconnects since the mining process started. `TarT` is the fan
controller's setpoint for ASIC average temperature (`TAvg`), not the limit for
`TMax`. Status shows the difference as `TAvg vs target`. Health warnings use
absolute measured temperatures independently of the setpoint.

Thermal Key never sums `NETFAIL`. Unknown layouts (including Avalon Q) are
reported as unverified. The optional Q JSON `diagnostics` section, Guardian
snapshots, and health JSONL report the fields separately without publishing
raw outage timestamps. The legacy `net_failures_total` and `thermal_headroom`
fields may be null; neither a history nor a setpoint proves a current fault.

## Fleet workflows

```bash
thermal-key avalon -H 192.0.2.10,192.0.2.11,192.0.2.12 status
```

```
HOST             HASHRATE   TEMP   FAN  POWER   M  UPTIME
----------------------------------------------------------------------
192.0.2.10        40.1 TH/s   63C  100%  1215W   M  2h 15m
192.0.2.11        39.8 TH/s   61C  100%  1210W   M  5h 30m
192.0.2.12        OFFLINE
```

## Web UI auth and recovery

Only `thermal-key avalon ... auth` needs SecretSpec (0.21.1 or later) and
an OS keyring. From the checkout, provision the Avalon web password interactively:

```bash
secretspec --file thermal_key/secretspec.toml --reason "Set local Avalon web password" \
  set MINER_WEB_PASSWORD --provider keyring --profile default
thermal-key avalon -H IP auth
```

The command targets one explicit private or loopback IPv4 address and uses one
stored password. It won't proceed if the keyring entry is unavailable. It
reports whether the miner acknowledged authentication without fetching or
printing a web session cookie. The legacy `thermal.py` auth form remains
available for existing integrations but accepts a password in its arguments.

If you are locked out of the web UI, you can retrieve the auth hash with:

```bash
thermal-key avalon -H IP getauth
```

Sensitive recovery values are redacted by default. Use `--show-secrets` only
when you can protect the terminal output.

Then use the optional recovery helper:

```bash
python3 password.py -d IP -w wordlist.txt
# add --show-secrets only if you need full hash/cookie output
```

Recovery uses a truncated auth hash. A match is an unverified candidate, not proof of the original password. The candidate password is printed even without `--show-secrets`; protect terminal output accordingly. Wordlists must be UTF-8, and spaces within each line are preserved.

## Security notice

The CGMiner API on port 4028 has no authentication. Anyone on your network can control your miner.

Recommendations:
- Isolate miners on a dedicated VLAN
- Firewall port 4028 from untrusted networks
- Use a strong web UI password

## Testing

```bash
./scripts/test.sh
```

If devices are offline, you can skip them:

```bash
TK_SKIP_OFFLINE=1 ./scripts/test.sh
```

For a strictly hardware-free run, use `./scripts/test.sh --offline`.

## Website

The project homepage is published from `docs/` via GitHub Pages.

## Socials

- X: https://x.com/marsmensch
- GitHub: https://github.com/mars-llm/thermal-key
- Homepage: https://mars-llm.github.io/thermal-key/

## License

MIT - See [LICENSE](LICENSE)
