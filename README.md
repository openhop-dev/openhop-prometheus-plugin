# openHop Prometheus plugin

A lightweight openHop Repeater plugin that exports Repeater telemetry as Prometheus metrics and serves a small embedded dashboard.

The repository is currently private. Publication is a separate decision from building or tagging a release.

## Runtime flow

```text
openHop Repeater API
    -> /api/stats (required)
    -> additional mesh endpoints (best-effort)
openhop-prometheus plugin
    -> in-memory metric snapshot
Prometheus
    -> scrape /metrics
```

The plugin does not run a second host collector. System metrics come from the Repeater `sensors.readings` `hardware_stats` payload when available.

## Plugin data

The plugin manager should provide:

```text
OPENHOP_PLUGIN_DATA=/var/lib/openhop_repeater/plugins/openhop.prometheus/data
```

With `OPENHOP_PLUGIN_DATA` set, the plugin reads:

```text
$OPENHOP_PLUGIN_DATA/config.json
```

### Runtime storage and upgrades

The dashboard runtime bridge requires **openHop Repeater 1.1.2 or later** and
Linux with a writable, shared `/dev/shm` tmpfs. Standard native and single-container
Repeater installations already provide this; no new listener, mount or systemd
setting is needed. If the manager and plugin run in separate containers, they must
see the same tmpfs and run under a compatible service UID.

Upgrade through Plugin Manager: stop Prometheus, upload the new wheel, then start
Prometheus again. A catalogue update uses the same versioned wheel and manages the
restart. Existing settings, the Repeater API token and completed action IDs are
retained; there is no need to reconfigure the exporter. Uploading a local wheel
alone does not restart an already-running plugin on older Repeater versions.

- `config.json` holds settings. Collection, dashboard polling, error reporting and
  shutdown never rewrite it. An old `_runtime` field is ignored and left untouched
  during upgrade; the next intentional settings save removes that obsolete field.
- `runtime.json` is a stable compatibility symlink into an owned, mode-0700
  `/dev/shm/openhop-prometheus-<uid>-<instance-hash>/` directory. The instance hash
  is derived from the canonical plugin data directory. Only the mode-0600 RAM
  target is atomically replaced, including during a five-second status heartbeat.
  Snapshot size is limited to 256 KiB; the metric preview is trimmed if necessary,
  without changing the Prometheus cache or metric counts.
- The dashboard reads runtime separately through the existing protected
  `/api/plugins/runtime` endpoint. Polls and scrapes do not start a collection or
  persist a status snapshot. Stopped snapshots are labelled stopped; a running
  snapshot that has not refreshed for 30 seconds becomes stale, not healthy.
- RAM state is recreated on plugin start after a reboot or container replacement;
  the persistent link is reused. An unavailable snapshot is shown as unavailable,
  rather than falling back to legacy status in settings.
- `action-state.json` remains persistent to prevent completed Refresh/Test requests
  being replayed after restart or upgrade. It is written only for a new requested
  action, not periodically. This is completed-request deduplication, not a claim
  of crash-proof exactly-once action execution.

If RAM publication is unavailable, collection and `/metrics` continue to work,
while the dashboard reports unavailable or expired status. Plugin Manager logs
show `runtime_snapshot_unavailable` or a bounded `runtime_snapshot` failure.
Check that `/dev/shm` really is tmpfs, that manager/plugin see the same mount, that
private runtime files belong to their service UID, and that `data/runtime.json`
is not an unrelated regular file or foreign link. Restart the plugin after fixing
startup storage access. There is **no persistent-file fallback**.

Routine successful-collection detail is DEBUG only. First failures and recoveries
remain visible at the default INFO level; continuing failures are summarized at
most once every five minutes per subsystem, including changing exception text.
Set the plugin log level to DEBUG for opt-in troubleshooting, or inherit
`OPENHOP_PROMETHEUS_LOG_LEVEL=DEBUG` as described below. Debug logs and
action/configuration changes can still write to persistent storage.
**Tmpfs may use swap**; this repair removes routine plugin file/log writes,
not every possible physical storage write by Linux or Repeater.

### Log level

Open **Settings → Plugin runtime → Log level**, choose a level, then select
**Save & restart**. The same setting is available as `log_level` in the existing
`$OPENHOP_PLUGIN_DATA/config.json` file; for example, set `"log_level": "WARNING"`.

- Supported selections are `DEBUG`, `INFO`, `WARNING`, `ERROR` and `CRITICAL`.
- The default is `"log_level": ""` (**Default (inherit)**). A missing key, JSON
  `null` or a whitespace-only value also inherits. Existing configurations do not
  need a migration or a background rewrite.
- A nonempty `log_level` takes precedence over `OPENHOP_PROMETHEUS_LOG_LEVEL`.
  When inheriting, the environment chooses the level, falling back to INFO when
  absent or invalid. JSON level names are case-insensitive and trim surrounding
  whitespace; invalid nonempty values are rejected.
- Normal UI saves restart the plugin. Manual file edits are loaded at the next
  collection cycle, including removing an override to restore the inherited
  level. Loading/applying the level does not rewrite the settings file.

DEBUG is intended for temporary diagnosis: it enables collection detail that
Repeater may persist in its plugin log. Select a quieter level afterward, or
return to **Default (inherit)** if the environment already sets the desired level.

## Endpoints exposed by this plugin

Default listener:

```text
http://127.0.0.1:9109/metrics
http://127.0.0.1:9109/healthz
```

Collection runs in the background. Scrapes read a thread-safe snapshot and do not block on live Repeater API calls.
The metrics and health endpoints have no application-level authentication. Keep the default loopback bind unless a remote scraper needs access; for a LAN/VPN bind, restrict port 9109 to trusted monitoring hosts with network controls. The Repeater dashboard's JWT protects its `/api/plugins/settings` and `/api/plugins/runtime` endpoints, not this separate scrape listener. Plugin HTML and JavaScript are publicly served; the protected API enforces settings access.

## config.json

Default configuration:

```json
{
  "bind_host": "127.0.0.1",
  "port": 9109,
  "metrics_path": "/metrics",
  "collection_interval_seconds": 30,
  "collection_timeout_seconds": 10,
  "repeater_enabled": true,
  "repeater_scheme": "http",
  "repeater_host": "127.0.0.1",
  "repeater_port": 8000,
  "repeater_stats_path": "/api/stats",
  "repeater_api_token": "",
  "repeater_verify_tls": true,
  "log_level": "",
  "test_endpoint_request_id": "",
  "test_repeater_request_id": "",
  "refresh_request_id": ""
}
```

If `/api/stats` requires auth, set `repeater_api_token`. The plugin sends it as `X-API-Key` (and strips an accidental leading `Bearer ` if pasted).

## Repeater API sources

Required source:

- `/api/stats`

Additional mesh analytics sources (best-effort):

- `/api/packet_stats?hours=24`
- `/api/packet_type_stats?hours=24`
- `/api/route_stats?hours=24`
- `/api/lbt_diagnostics?hours=24`
- `/api/noise_floor_stats?hours=24`
- `/api/neighbor_links?active_within_seconds=90&limit=500`

Per-endpoint status:

- `openhop_repeater_api_endpoint_up{endpoint="..."}`
- `openhop_repeater_api_endpoint_response_bytes{endpoint="..."}`

Failures on optional endpoints do not fail the entire scrape.

## Metric families

Repeater counters and gauges from `/api/stats` include examples such as:

```text
openhop_repeater_rx_packets_total
openhop_repeater_forwarded_packets_total
openhop_repeater_crc_errors_total
openhop_repeater_uptime_seconds
openhop_repeater_noise_floor_dbm
openhop_repeater_recent_packets
openhop_repeater_recent_rssi_dbm{stat="min|max|avg"}
openhop_repeater_recent_snr_db{stat="min|max|avg"}
```

System-health sensor mappings include:

```text
openhop_system_cpu_usage_percent
openhop_system_memory_used_bytes
openhop_system_disk_usage_percent
openhop_system_network_transmit_bytes_total
openhop_system_temperature_celsius{sensor="..."}
openhop_system_info
```

Additional mesh analytics mappings include:

```text
openhop_repeater_window_total_packets
openhop_repeater_window_packet_type_total_packets{packet_type="..."}
openhop_repeater_window_route_total_packets{route="..."}
openhop_repeater_lbt_retry_rate_percent
openhop_repeater_noise_floor_average_dbm
openhop_repeater_neighbor_link_sample_count{peer_hash="...",path_hash_size="..."}
```

### Multi-radio observations

New radio families use the configured **`radio_id`**, not a radio's list position,
transport address or backend type. IDs are unique within a Repeater; always keep
Prometheus `job` and `instance` alongside `radio_id` when combining targets.
All existing metric names, labels and meanings remain unchanged.

| Families (prefix `openhop_repeater_radio_`) | Meaning |
|---|---|
| `profile_info{radio_id,radio_type}`, `is_default` | Configured stack identity and default selection; not individual link health. |
| `configured_frequency_hertz`, `configured_bandwidth_hertz`, `configured_spreading_factor`, `configured_coding_rate`, `configured_preamble_symbols`, `configured_tx_power_dbm` | Configured RF profile, not hardware readback. |
| `noise_floor_dbm{radio_id}` | Cached noise sample for this radio. The API supplies no measurement age and can retain an older value after a read failure. |
| `channel_current_airtime_seconds`, `channel_max_airtime_seconds`, `channel_utilization_percent` | The radio's **channel duty-budget view**, potentially shared with other radios. Utilization is percent of the configured allowance, not wall-clock channel occupancy. Never sum these views across radios. |
| `window_received_packets`, `window_packet_transmissions`, `window_duplicate_packets`, `window_not_forwarded_packets` | RX records (including duplicates), successful egress IDs on packet rows, duplicate RX records, and RX records not forwarded. Not-forwarded includes consumed packets; it is not exclusively an error count. |
| `window_rssi_dbm`, `window_snr_db` | Average received signal from the packet analysis window; absent when the API reports no signal. |
| `window_egress_transmissions`, `window_egress_successful_transmissions`, `window_egress_failed_transmissions` | Recorded **physical-egress outcomes** from LBT diagnostics, including redundancy copies and failed sends. Successful backend sends do not establish over-air delivery or acknowledgements. |
| `window_lbt_attempts`, `window_lbt_retry_packets`, `window_lbt_retry_rate_percent`, `window_lbt_first_attempt_success_rate_percent`, `window_lbt_avg_attempts`, `window_lbt_p95_attempts`, `window_lbt_busy_channel_events`, `window_lbt_has_data` | Per-egress LBT diagnostics, using the backend's attempt convention. |
| `recent_rx_packets`, `recent_tx_packets`, `recent_duplicate_packets`, `recent_rssi_dbm{stat="min\|max\|avg"}`, `recent_snr_db{stat="min\|max\|avg"}` | Attributed observations within the bounded recent **parent-record sample**, not all physical receptions. Nested duplicates are not flattened. |
| `last_rx_timestamp_seconds`, `last_rx_rssi_dbm`, `last_rx_snr_db` | Latest explicitly attributed RX record in that sample. A missing signal on the latest record is not replaced with an older signal. |

These observation families are **gauges**, not cumulative counters. `window_*`
families have `window_hours="24"`, matching the existing optional API requests.
The backend may cache packet analysis for up to 60 seconds. Changing Grafana's
time range does not change that rolling API window, and stored history may cover
less than the full window. Do **not** apply `rate()` or `increase()` to window or
recent-sample gauges, or accumulate successive overlapping snapshots.

Logical forwarding and radio transmissions are different quantities. One packet
forwarded through a bridge can occupy more than one egress radio. Packet-row TX
counts identify successful egresses but do not enumerate every redundancy copy;
the separate physical-egress families include recorded redundancy and failures.
Do not add any of these to logical forwarded-packet totals as unique traffic.
Unattributed window observations are exported as
`openhop_repeater_radio_window_unattributed_rx_packets`,
`..._unattributed_tx_packets` and `..._unattributed_egress_transmissions`, with
`window_hours` but **without** a fabricated radio label.

Radio fields are feature-detected. Older APIs still export the existing metrics;
missing per-radio measurements remain absent rather than becoming zero. Unknown
packet radio IDs are never assigned to the default radio. Scalar noise and
channel-budget readings can be attributed only when the API explicitly identifies
one radio as its sole default. Local-origin TX records without ingress identity
do not contribute placeholder RSSI/SNR to a receiving radio. The API can itself
substitute zero signal values on some receive paths; the exporter cannot recover
missing measurement validity that the producer did not retain. As with legacy
metrics, failure of the required stats request retains the last cached snapshot;
check `openhop_repeater_up`, `openhop_prometheus_collector_up{collector="repeater"}`
and collector age before interpreting cached values as current. An optional
endpoint failure omits its radio measurements on the next successful stats cycle.
Zero recent-sample counts mean no **explicitly attributed** parent records, not
proof of no physical traffic. Unwrapped single-radio records can have null radio
IDs; use the unchanged legacy counters for those records.

**Backend gap:** current APIs do not expose complete lifetime per-radio RX/TX
counts, per-radio cumulative CRC counters, or independent physical-radio airtime
accumulators. Shared `airtime_radios` totals are not independent counters. Those
charts require backend instrumentation; this plugin deliberately does not invent
them or split the node-wide totals.

## Privacy and cardinality

The exporter intentionally does not expose payload bodies, raw packet bytes, JWT/API tokens, or GPS coordinates.

By request, neighbor-link metrics include `peer_hash` and `path_hash_size` labels from `/api/neighbor_links`.

## Grafana

Seven ready-to-import dashboards are provided in [`grafana/dashboards/`](grafana/dashboards/). Four of them mirror pages of the Repeater UI; the dedicated Multi-radio dashboard uses the attributed observations above. Import is an operator action, not part of installing or building the plugin.

**Multi-radio is optional, not the default.** Single-radio installations can keep
using Overview, Traffic and RF, and the other regular dashboards. The Multi-radio
dashboard is a separate view for operators who need it; installing this plugin
does not import dashboards or change Grafana's home/default dashboard.

| Dashboard | File | Content |
|---|---|---|
| Overview | [openhop-overview.json](`grafana/dashboards/openhop-overview.json`) | Uptime, neighbours, RX, forward, dropped and CRC counters, hash cache, packet rates, airtime utilization, noise floor |
| Traffic and RF | [openhop-traffic-rf.json](`grafana/dashboards/openhop-traffic-rf.json`) | RSSI, SNR and noise floor, route, packet type and drop reason breakdowns, errors, duplicates |
| RF Health Correlation | [openhop-rf-health.json](`grafana/dashboards/openhop-rf-health.json`) | Noise floor against CRC errors and traffic, signal vs noise, CRC error ratio, drop reasons over time, LBT (listen before talk) diagnostics, data quality |
| Neighbors | [openhop-neighbors.json](`grafana/dashboards/openhop-neighbors.json`) | Neighbour population (all, repeaters, zero-hop), active links, per-link table, EWMA RSSI, SNR and score, link age, samples and duplicate ratio |
| Exporter health | [openhop-exporter-health.json](`grafana/dashboards/openhop-exporter-health.json`) | Exporter availability, scrape and collection errors, collection duration |
| Multi-radio | [openhop-multi-radio.json](`grafana/dashboards/openhop-multi-radio.json`)| Job/instance/radio selectors, independently attributed traffic and signal, physical-egress outcomes and explicitly shared channel budgets |
| System | [openhop-system.json](`grafana/dashboards/openhop-system.json`) | CPU, memory, disk, network usages, temperature and frequency |

### Overview

![openHop Overview dashboard](grafana/screenshots/overview.jpg)

### Traffic and RF

![openHop Traffic and RF dashboard](grafana/screenshots/traffic-and-rf.jpg)

### RF Health Correlation

![openHop RF Health Correlation dashboard](grafana/screenshots/rf-health-correlation.jpg)

### Neighbors

![openHop Neighbors dashboard](grafana/screenshots/neighbors.jpg)

### Exporter health

![openHop Exporter health dashboard](grafana/screenshots/health.jpg)

### System info

![openHop System dashboard](grafana/screenshots/system.jpg)

### Prerequisites

Prometheus must scrape the exporter. Match the scrape interval to `collection_interval_seconds` (30 seconds by default), since the exporter only refreshes its snapshot at that pace:

```yaml
scrape_configs:
  - job_name: openhop
    scrape_interval: 30s
    metrics_path: /metrics
    static_configs:
      - targets: ["127.0.0.1:9109"]
```

### Import

1. In Grafana, open **Dashboards**, then **New**, then **Import**.
2. Upload one of the JSON files.
3. Pick your Prometheus data source when Grafana asks for it.
4. Repeat for the other dashboards.

Importing again with the same file updates the existing dashboard instead of duplicating it. The dashboards declare their data source as an import input, so Grafana file provisioning does not apply to them as is.

### Variables

| Variable | Purpose |
|---|---|
| `Instance` | Filters the panels of every dashboard except Exporter health on the Prometheus `instance` label. Defaults to all instances. |
| `Job` | Exporter health and Multi-radio dashboards. Discovery is scoped to the appropriate exporter/radio metadata. The Exporter health tile uses current `up` samples for those jobs. Defaults to all discovered matching jobs, not all jobs in the data source. |
| `Radio` | Multi-radio dashboard only. Discovers configured `radio_id` values within the selected jobs and instances. Radio panels retain target and radio identity; the separately labeled combined logical panels intentionally ignore this selector. |
| `Path Hash Mode` | Neighbors dashboard only. Single choice: keeps the links whose peers are identified with a 1, 2 or 3 byte path hash (`path_hash_size` label), or all of them. Defaults to `All`. |
| `Peer` | Neighbors dashboard only. Filters the per-link panels on the `peer_hash` label, within the selected `Path Hash Mode`. Defaults to all peers. |
| `Rate window` | Window used by `rate()` for the per-hour packet rates, the Rx/Tx airtime and the exporter error rates. Defaults to `5m`. |

If a rate panel is empty, increase `Rate window` to at least four times your scrape interval. A window that holds fewer than two samples makes `rate()` return nothing.

### Reading the panels

- The route, packet type and drop reason bars, and the `(window)` stat tiles, come from the `openhop_repeater_window_*` gauges. They describe the Repeater's current analysis window, not the Grafana time range.
- The RX, Forward, Dropped and CRC tiles of the Overview use `increase()` on the `*_total` counters, so they follow the selected time range.
- The Repeater stores its own statistics in a volatile database when `storage.volatile_dir` points to a tmpfs. Prometheus keeps the history on the Grafana side, so these dashboards remain available across Repeater restarts.
- The Links table of the Neighbors dashboard shows one row per repeater (`instance`) and peer, so two repeaters hearing the same peer are never merged. The per-link graphs prefix their legend with the instance for the same reason.
- The five original dashboards retain the legacy node-wide/default-radio metric views; they do not separate physical radios. Use Multi-radio for `radio_id`-attributed observations. Its rolling windows and recent samples are gauges, not lifetime traffic counters. Missing backend measurements remain `NO DATA`, not an invented zero.

## Development

### Plugin manifest

`openhop-plugin.json` declares a Python runtime plugin with embedded UI assets:

```json
{
  "schema": 1,
  "id": "openhop.prometheus",
  "runtime": {
    "type": "python",
    "entrypoint": "openhop-prometheus"
  },
  "ui": {
    "type": "application",
    "entry": "ui/index.html"
  }
}
```

Wheel data files include:

```text
share/openhop/plugins/openhop.prometheus/openhop-plugin.json
share/openhop/plugins/openhop.prometheus/config.default.json
share/openhop/plugins/openhop.prometheus/ui/index.html
share/openhop/plugins/openhop.prometheus/ui/app.js
share/openhop/plugins/openhop.prometheus/ui/styles.css
share/openhop/plugins/openhop.prometheus/ui/assets/prometheus-logo.svg
share/openhop/plugins/openhop.prometheus/ui/assets/PROMETHEUS-LICENSE
share/openhop/plugins/openhop.prometheus/ui/assets/PROVENANCE.md
```

### Standalone development

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -e '.[dev,browser]'
playwright install chromium
openhop-prometheus
```

### Testing

```bash
python -m compileall -q src tests
pytest -q
node --check ui/app.js
```

### Build wheel

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip build
python -m build --wheel
```

Output example:

```text
dist/openhop_prometheus_plugin-1.1.1-py3-none-any.whl
```

The openHop plugin manager installs the wheel release asset. See
[CHANGELOG.md](CHANGELOG.md) for release changes.

### UI development

The embedded UI follows the openHop NOMAD plugin light/dark palette. The official
Prometheus logo is bundled offline under `ui/assets/`, with pinned provenance
and its upstream license. All five dashboard tabs and settings remain available.

Run browser regressions explicitly (otherwise they skip without Playwright):

```bash
.venv/bin/pip install -e '.[dev,browser]'
.venv/bin/playwright install chromium
.venv/bin/pytest -q
```

Browser tests use an in-memory settings API, not a live Repeater.

## CLI diagnostics

```bash
openhop-prometheus --check-config
openhop-prometheus --once
openhop-prometheus --dump-metrics
```
