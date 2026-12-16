"""Offline acceptance for the additive multi-radio Grafana export.

Run with the repository interpreter and no inherited PYTHONPATH. The optional
real-engine tests use PROMTOOL (or promtool on PATH); they never start a service.
DASHBOARD_EVIDENCE_DIR retains query inventories and engine fixtures/results.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from collections import Counter
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DASHBOARDS = ROOT / "grafana" / "dashboards"
DASHBOARD = DASHBOARDS / "openhop-multi-radio.json"
REQUIRED_DASHBOARD_UIDS = {
    "openhop-exporter-health",
    "openhop-multi-radio",
    "openhop-neighbors",
    "openhop-overview",
    "openhop-rf-health",
    "openhop-system-pi",
    "openhop-traffic-rf",
}
DATASOURCE = {"type": "prometheus", "uid": "${DS_PROMETHEUS}"}


def load_dashboard():
    assert DASHBOARD.is_file(), "Missing dedicated multi-radio dashboard"
    return json.loads(DASHBOARD.read_text())


def walk_panels(panels):
    for panel in panels:
        yield panel
        yield from walk_panels(panel.get("panels", []))


def panel_section(panel):
    section = None
    for item in walk_panels(load_dashboard()["panels"]):
        if item["type"] == "row":
            section = item["title"]
        if item["id"] == panel["id"]:
            return section
    raise AssertionError(f"Panel {panel['id']} is not in the dashboard")


def test_dashboard_exports_have_required_and_unique_uids():
    uids = [json.loads(path.read_text())["uid"] for path in DASHBOARDS.glob("*.json")]
    assert all(isinstance(uid, str) and uid.strip() for uid in uids)
    assert len(set(uids)) == len(uids), "Dashboard UIDs must be unique"
    assert REQUIRED_DASHBOARD_UIDS <= set(uids)


def test_multi_radio_is_a_separate_importable_dashboard():
    dashboard = load_dashboard()
    assert dashboard["uid"] == "openhop-multi-radio"
    assert dashboard["schemaVersion"] >= 39
    assert dashboard["title"] == "Multi-radio"
    assert dashboard["__inputs"] == [
        {
            "name": "DS_PROMETHEUS",
            "label": "Prometheus",
            "description": "Prometheus data source scraping the openHop plugin",
            "type": "datasource",
            "pluginId": "prometheus",
            "pluginName": "Prometheus",
        }
    ]
    panels = list(walk_panels(dashboard["panels"]))
    assert panels
    ids = [panel["id"] for panel in panels]
    assert len(set(ids)) == len(ids), "Panel IDs must be unique, including nested rows"
    for panel in panels:
        grid = panel["gridPos"]
        assert 0 <= grid["x"] < 24
        assert 0 < grid["w"] <= 24 - grid["x"]
        assert grid["y"] >= 0 and grid["h"] > 0
        assert panel["type"] in {"row", "stat", "timeseries"}
        if panel.get("targets"):
            assert panel["datasource"] == DATASOURCE
            assert all(target["datasource"] == DATASOURCE for target in panel["targets"])
            refs = [target["refId"] for target in panel["targets"]]
            assert len(set(refs)) == len(refs)


def test_multi_radio_opens_with_compact_status_and_charts_not_a_reading_note():
    dashboard = load_dashboard()
    panels = list(walk_panels(dashboard["panels"]))
    reference = json.loads((DASHBOARDS / "openhop-overview.json").read_text())
    reference_stats = [panel for panel in reference["panels"] if panel["type"] == "stat"]
    reference_chart_top = min(
        panel["gridPos"]["y"] for panel in reference["panels"] if panel["type"] == "timeseries"
    )

    assert not any(panel["type"] == "text" for panel in panels), (
        "No documentation banner in the dashboard"
    )
    assert dashboard["panels"][0]["type"] == "row"
    assert dashboard["panels"][0]["title"] == "Status"
    source_metrics = (
        "openhop_repeater_up",
        "openhop_prometheus_collector_up",
        "openhop_prometheus_collector_stale_seconds",
    )
    targets = metric_targets()
    status_panels = [targets[metric][0] for metric in source_metrics]
    assert len({panel["id"] for panel in status_panels}) == 3, (
        "Keep health and age in separate compact cards"
    )
    for panel in status_panels:
        assert panel["gridPos"]["y"] == 1
        assert panel["gridPos"]["h"] == reference_stats[0]["gridPos"]["h"]
        assert len(panel["title"]) <= 24
    charts = [panel for panel in panels if panel["type"] == "timeseries"]
    assert min(panel["gridPos"]["y"] for panel in charts) <= reference_chart_top
    assert all(
        not panel["title"].startswith(("Per-radio -", "Combined repeater -")) for panel in panels
    )


def test_selector_chain_discovers_only_profiled_targets_without_wildcard_all():
    variables = load_dashboard()["templating"]["list"]
    assert [variable["name"] for variable in variables] == ["job", "instance", "radio"]
    queries = [
        "label_values(openhop_repeater_radio_profile_info, job)",
        'label_values(openhop_repeater_radio_profile_info{job=~"$job"}, instance)',
        'label_values(openhop_repeater_radio_profile_info{job=~"$job",instance=~"$instance"}, radio_id)',
    ]
    for variable, query in zip(variables, queries):
        assert variable["type"] == "query"
        assert variable["datasource"] == DATASOURCE
        assert variable["multi"] is True and variable["includeAll"] is True
        assert variable.get("allValue") in (None, ""), "All must expand discovered values"
        assert variable["current"]["value"] == ["$__all"]
        assert variable["current"]["text"] == ["All"]
        assert variable["query"]["query"] == query
        assert variable["definition"] == query
        assert variable["refresh"] == 2
        assert not variable.get("regex"), "Do not silently discard valid radio IDs"
    assert [variable["label"] for variable in variables] == ["Job", "Instance", "Radio"]


def metric_targets():
    """Inventory the actual exported queries, including nested row panels."""
    result = {}
    for panel in walk_panels(load_dashboard()["panels"]):
        for target in panel.get("targets", []):
            match = re.match(r"(?:rate\()?([a-zA-Z_:][a-zA-Z0-9_:]*)", target["expr"])
            assert match, target["expr"]
            metric = match[1]
            assert metric not in result, f"Unexpected duplicate metric query: {metric}"
            result[metric] = (panel, target)
    return result


def assert_radio_metrics(expected):
    actual = metric_targets()
    for suffix, unit in expected.items():
        metric = "openhop_repeater_radio_" + suffix
        assert metric in actual, f"Missing radio panel query for {metric}"
        panel, target = actual[metric]
        expr = target["expr"]
        assert re.fullmatch(re.escape(metric) + r"\{[^{}]+\}", expr), (
            "Window/recent/channel gauges must be plotted directly, never rate/increase/sum",
            expr,
        )
        for label, variable in (("job", "job"), ("instance", "instance"), ("radio_id", "radio")):
            assert f'{label}=~"${variable}"' in expr
            assert "{{" + label + "}}" in target["legendFormat"]
        assert panel_section(panel) in {"Traffic", "Radio", "Channel budget", "LBT"}
        defaults = panel["fieldConfig"]["defaults"]
        assert defaults["unit"] == unit
        assert defaults["noValue"] == "NO DATA", "Absent readings are not zero"
        if suffix.startswith("window_"):
            assert 'window_hours="24"' in expr
        if panel["type"] == "timeseries":
            assert defaults["custom"]["stacking"]["mode"] == "none"
            assert defaults["custom"]["spanNulls"] is False
    return actual


def test_packet_observations_do_not_mix_window_physical_or_recent_counts():
    groups = {
        "packet-row": [
            "window_received_packets",
            "window_packet_transmissions",
            "window_duplicate_packets",
            "window_not_forwarded_packets",
        ],
        "physical-egress": [
            "window_egress_transmissions",
            "window_egress_successful_transmissions",
            "window_egress_failed_transmissions",
        ],
        "recent": ["recent_rx_packets", "recent_tx_packets", "recent_duplicate_packets"],
    }
    expected = {suffix: "short" for suffixes in groups.values() for suffix in suffixes}
    actual = assert_radio_metrics(expected)
    panel_groups = []
    for group, suffixes in groups.items():
        panels = set()
        for suffix in suffixes:
            panel, _ = actual["openhop_repeater_radio_" + suffix]
            panels.add(panel["id"])
            assert ("recent" if group == "recent" else "24h") in panel["title"].lower()
        panel_groups.append(panels)
    for index, panels in enumerate(panel_groups):
        assert all(panels.isdisjoint(other) for other in panel_groups[index + 1 :])
    physical = actual["openhop_repeater_radio_window_egress_successful_transmissions"][0]
    assert "backend send results" in physical["description"]
    assert "not delivery acknowledgements" in physical["description"]
    assert "redundancy" in physical["description"]
    packet_tx = actual["openhop_repeater_radio_window_packet_transmissions"][0]
    assert "not all redundancy copies" in packet_tx["description"]


def test_current_source_health_and_collection_age_are_visible_not_historical():
    actual = metric_targets()
    radio_top = min(
        panel["gridPos"]["y"]
        for metric, (panel, _) in actual.items()
        if metric.startswith("openhop_repeater_radio_")
    )
    expected = {
        "openhop_repeater_up": "short",
        "openhop_prometheus_collector_up": "short",
        "openhop_prometheus_collector_stale_seconds": "s",
    }
    for metric, unit in expected.items():
        assert metric in actual, f"Missing current source freshness indicator: {metric}"
        panel, target = actual[metric]
        assert panel["type"] == "stat" and panel["gridPos"]["y"] < radio_top
        assert panel_section(panel) == "Status"
        assert target["instant"] is True and target["range"] is False
        assert 'job=~"$job"' in target["expr"]
        assert 'instance=~"$instance"' in target["expr"]
        assert "$radio" not in target["expr"]
        assert all("{{" + label + "}}" in target["legendFormat"] for label in ("job", "instance"))
        defaults = panel["fieldConfig"]["defaults"]
        assert defaults["unit"] == unit and defaults["noValue"] == "NO DATA"
        if "collector" in metric:
            assert 'collector="repeater"' in target["expr"]
        if metric.endswith("_up"):
            values = defaults["mappings"][0]["options"]
            assert values["0"]["text"] == "FAILED" and values["1"]["text"] == "OK"
    age = actual["openhop_prometheus_collector_stale_seconds"][0]
    assert "zero before first success" in age["description"]


def test_signal_readings_keep_rssi_snr_and_cached_noise_in_distinct_units():
    actual = assert_radio_metrics(
        {
            "recent_rssi_dbm": "dBm",
            "recent_snr_db": "dB",
            "noise_floor_dbm": "dBm",
        }
    )
    ids = set()
    for suffix in ("recent_rssi_dbm", "recent_snr_db", "noise_floor_dbm"):
        panel, target = actual["openhop_repeater_radio_" + suffix]
        ids.add(panel["id"])
        assert "min" not in panel["fieldConfig"]["defaults"], "Negative signal readings are valid"
        if suffix.startswith("recent_"):
            assert 'stat=~"min|max|avg"' in target["expr"]
            assert "{{stat}}" in target["legendFormat"]
        else:
            assert "cached" in panel["title"].lower()
            assert "measurement age is unknown" in panel["description"].lower()
    assert len(ids) == 3, "RSSI, SNR and noise have separate panels; no mixed axis units"


def test_channel_budget_is_not_physical_airtime_or_wall_clock_occupancy():
    actual = assert_radio_metrics(
        {
            "channel_current_airtime_seconds": "s",
            "channel_max_airtime_seconds": "s",
            "channel_utilization_percent": "percent",
        }
    )
    seconds = actual["openhop_repeater_radio_channel_current_airtime_seconds"][0]
    allowance = actual["openhop_repeater_radio_channel_max_airtime_seconds"][0]
    percent = actual["openhop_repeater_radio_channel_utilization_percent"][0]
    assert seconds["id"] == allowance["id"] != percent["id"]
    for panel in (seconds, percent):
        assert "shared" in panel["title"].lower()
        assert "never sum" in panel["description"]
    assert "configured allowance" in percent["description"]
    assert "not wall-clock occupancy" in percent["description"]
    assert "not independent physical airtime" in seconds["description"]


def test_lbt_diagnostics_separate_counts_percentages_attempts_and_data_presence():
    actual = assert_radio_metrics(
        {
            "window_lbt_attempts": "short",
            "window_lbt_retry_packets": "short",
            "window_lbt_busy_channel_events": "short",
            "window_lbt_retry_rate_percent": "percent",
            "window_lbt_first_attempt_success_rate_percent": "percent",
            "window_lbt_avg_attempts": "short",
            "window_lbt_p95_attempts": "short",
            "window_lbt_has_data": "short",
        }
    )
    presence, target = actual["openhop_repeater_radio_window_lbt_has_data"]
    assert presence["type"] == "stat"
    assert target["instant"] is True and target["range"] is False
    values = presence["fieldConfig"]["defaults"]["mappings"][0]["options"]
    assert values["0"]["text"] == "NO LBT RECORDS"
    assert values["1"]["text"] == "RECORDED"
    assert "not live radio health" in presence["description"]
    assert "cached" in presence["description"]
    attempts = actual["openhop_repeater_radio_window_lbt_avg_attempts"][0]
    percentages = actual["openhop_repeater_radio_window_lbt_retry_rate_percent"][0]
    counts = actual["openhop_repeater_radio_window_lbt_busy_channel_events"][0]
    assert len({attempts["id"], percentages["id"], counts["id"], presence["id"]}) == 4


def test_combined_repeater_queries_ignore_radio_without_losing_target_identity():
    actual = metric_targets()
    expected = {
        "openhop_repeater_forwarded_packets_total": "pps",
        "openhop_repeater_rx_packets_total": "short",
        "openhop_repeater_crc_errors_total": "short",
        "openhop_repeater_radio_window_unattributed_rx_packets": "short",
        "openhop_repeater_radio_window_unattributed_tx_packets": "short",
        "openhop_repeater_radio_window_unattributed_egress_transmissions": "short",
    }
    for metric, unit in expected.items():
        assert metric in actual, f"Missing separately labeled combined query: {metric}"
        panel, target = actual[metric]
        expr = target["expr"]
        assert panel_section(panel) == "Repeater"
        assert "ignores Radio" in panel["description"]
        assert panel["fieldConfig"]["defaults"]["unit"] == unit
        assert panel["fieldConfig"]["defaults"]["noValue"] == "NO DATA"
        assert 'job=~"$job"' in expr and 'instance=~"$instance"' in expr
        assert "$radio" not in expr and "radio_id" not in expr
        assert "{{job}}" in target["legendFormat"] and "{{instance}}" in target["legendFormat"]
        if metric == "openhop_repeater_forwarded_packets_total":
            assert expr == (
                'rate(openhop_repeater_forwarded_packets_total{job=~"$job",'
                'instance=~"$instance"}[5m])'
            )
        else:
            assert re.fullmatch(re.escape(metric) + r"\{[^{}]+\}", expr)
        if "unattributed" in metric:
            assert 'window_hours="24"' in expr
    physical = actual["openhop_repeater_radio_window_unattributed_egress_transmissions"][0]
    packet_rows = actual["openhop_repeater_radio_window_unattributed_tx_packets"][0]
    assert physical["id"] != packet_rows["id"], "Do not combine unlike unattributed TX counts"


def test_panel_help_explains_scope_window_freshness_without_a_text_banner():
    dashboard = load_dashboard()
    panels = list(walk_panels(dashboard["panels"]))
    assert not any(panel["type"] == "text" for panel in panels)
    assert all(panel.get("description") for panel in panels if panel.get("targets"))
    text = "\n".join(
        [dashboard["description"], *(panel.get("description", "") for panel in panels)]
    ).lower()
    for phrase in (
        "job / instance / radio",
        "combined repeater",
        "ignores radio",
        "rolling api window",
        "not the grafana time range",
        "bounded recent parent-record sample",
        "not delivery acknowledgements",
        "no data",
        "measured zero",
        "cached noise",
        "measurement age is unknown",
        "shared channel budget",
        "must not be summed",
        "configured allowance",
        "not wall-clock occupancy",
        "lifetime radio rx/tx/crc",
        "independent physical airtime",
        "not available",
        "source health",
        "collection age",
        "retains cached",
        "optional endpoints",
    ):
        assert phrase in text, f"Missing dashboard semantics: {phrase}"


@pytest.fixture(scope="session")
def evidence_dir(tmp_path_factory):
    configured = os.environ.get("DASHBOARD_EVIDENCE_DIR")
    path = Path(configured) if configured else tmp_path_factory.mktemp("grafana")
    path.mkdir(parents=True, exist_ok=True)
    return path


def save_json(path, data):
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")


def test_complete_query_inventory_and_nonoverlapping_new_panels(evidence_dir):
    paths = sorted(DASHBOARDS.glob("*.json"))
    inventory = []
    for path in paths:
        dashboard = json.loads(path.read_text())
        panels = list(walk_panels(dashboard["panels"]))
        queries = [
            {
                "panel_id": panel["id"],
                "title": panel["title"],
                "unit": panel.get("fieldConfig", {}).get("defaults", {}).get("unit"),
                "datasource": panel.get("datasource"),
                "transformations": panel.get("transformations", []),
                **target,
            }
            for panel in panels
            for target in panel.get("targets", [])
        ]
        inventory.append(
            {
                "file": path.name,
                "uid": dashboard["uid"],
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "inputs": dashboard.get("__inputs", []),
                "variables": dashboard.get("templating", {}).get("list", []),
                "panel_count": len(panels),
                "panel_ids": [panel["id"] for panel in panels],
                "query_count": len(queries),
                "queries": queries,
            }
        )
    inventory_path = evidence_dir / "dashboard-query-inventory.json"
    save_json(inventory_path, inventory)
    saved = json.loads(inventory_path.read_text())
    assert Counter(item["file"] for item in saved) == Counter(path.name for path in paths)
    current = next(item for item in saved if item["file"] == DASHBOARD.name)
    assert current["query_count"] == len(metric_targets())
    assert set(metric_targets()) <= {record["metric"] for record in engine_records()}
    panels = list(walk_panels(load_dashboard()["panels"]))
    for index, left in enumerate(panels):
        a = left["gridPos"]
        for right in panels[index + 1 :]:
            b = right["gridPos"]
            overlap = (
                a["x"] < b["x"] + b["w"]
                and b["x"] < a["x"] + a["w"]
                and a["y"] < b["y"] + b["h"]
                and b["y"] < a["y"] + a["h"]
            )
            assert not overlap, f"Overlapping panels {left['id']} and {right['id']}"


MAIN_JOB = "openhop-main"
NODE_A = "node-a:9108"
NODE_B = "node-b:9108"
SPECIAL_JOB = "openhop.prod+(blue)"
SPECIAL_INSTANCE = "node[west].example:9108"
SPECIAL_RADIO = "roof[1]+(aux).x|spare"
PROFILE = "openhop_repeater_radio_profile_info"


def labelset(metric, labels):
    return (
        (metric or "")
        + "{"
        + ",".join(f"{key}={json.dumps(value)}" for key, value in sorted(labels.items()))
        + "}"
    )


def radio_fixture_values(seed):
    """Synthetic values under the real producer's label/name/type contract.

    Deliberately not derived from the dashboard: a misspelled metric cannot
    create its own passing fixture. Window/recent values are non-monotonic.
    """
    outcomes = 0 if seed == 2 else seed * 20 + 10
    failed = 0 if seed == 2 else seed
    return {
        "window_received_packets": seed * 100 + 30,
        "window_packet_transmissions": seed * 10 + 5,
        "window_duplicate_packets": seed * 2,
        "window_not_forwarded_packets": seed * 5,
        "window_egress_transmissions": outcomes,
        "window_egress_successful_transmissions": outcomes - failed,
        "window_egress_failed_transmissions": failed,
        "recent_rx_packets": seed * 3 + 1,
        "recent_tx_packets": seed * 2,
        "recent_duplicate_packets": seed,
        "noise_floor_dbm": None if seed == 4 else -90 - seed * 5,
        # Both radios on node A expose the SAME shared budget, not two budgets.
        "channel_current_airtime_seconds": 1.25 if seed in (1, 2) else 2.5,
        "channel_max_airtime_seconds": 10,
        "channel_utilization_percent": 12.5 if seed in (1, 2) else 25,
        "window_lbt_attempts": outcomes * 2,
        "window_lbt_retry_packets": 0 if seed == 2 else seed * 2,
        "window_lbt_busy_channel_events": 0 if seed == 2 else seed * 4,
        "window_lbt_retry_rate_percent": None if seed == 2 else 10,
        "window_lbt_first_attempt_success_rate_percent": None if seed == 2 else 90,
        "window_lbt_avg_attempts": None if seed == 2 else 1.25,
        "window_lbt_p95_attempts": None if seed == 2 else 3,
        "window_lbt_has_data": 0 if seed == 2 else 1,
    }


def engine_records():
    records = []

    def add(metric, labels, value, *, current=True, counter_rate=None):
        if value is not None:
            records.append(
                {
                    "metric": metric,
                    "labels": labels,
                    "value": value,
                    "current": current,
                    "counter_rate": counter_rate,
                }
            )

    # Two radios on one target; another target shares porch; special-regex
    # values; unrelated job; undiscovered instance; and regex-matching decoys.
    radios = [
        (MAIN_JOB, NODE_A, "porch", 1, True),
        (MAIN_JOB, NODE_A, "roof", 2, True),
        (MAIN_JOB, NODE_B, "porch", 3, True),
        (SPECIAL_JOB, SPECIAL_INSTANCE, SPECIAL_RADIO, 4, True),
        ("unrelated", NODE_A, "porch", 8, False),
        (MAIN_JOB, "orphan:9108", "porch", 9, False),
        (SPECIAL_JOB, SPECIAL_INSTANCE, "spare", 10, False),
        ("openhopXproddblue", "nodewXexample:9108", "spare", 11, False),
    ]
    targets = {}
    for job, instance, radio, seed, profiled in radios:
        labels = {"job": job, "instance": instance, "radio_id": radio}
        targets.setdefault((job, instance), seed)
        if profiled:
            add(PROFILE, {**labels, "radio_type": "modem_tcp"}, 1)
        for suffix, value in radio_fixture_values(seed).items():
            metric = "openhop_repeater_radio_" + suffix
            extra = {"window_hours": "24"} if suffix.startswith("window_") else {}
            add(metric, {**labels, **extra}, value)
            if extra:
                add(metric, {**labels, "window_hours": "1"}, 9999)
        if seed != 4:
            for stat, rssi, snr in (("min", -120, -12), ("max", -90, 8), ("avg", -105, -2)):
                add("openhop_repeater_radio_recent_rssi_dbm", {**labels, "stat": stat}, rssi + seed)
                if seed != 2:  # RSSI can exist even when SNR is unavailable.
                    add(
                        "openhop_repeater_radio_recent_snr_db", {**labels, "stat": stat}, snr + seed
                    )
            add("openhop_repeater_radio_recent_rssi_dbm", {**labels, "stat": "median"}, 9999)
            add("openhop_repeater_radio_recent_snr_db", {**labels, "stat": "median"}, 9999)
    for (job, instance), seed in targets.items():
        labels = {"job": job, "instance": instance}
        # node B keeps old radio cache after a failed required primary call.
        add("openhop_repeater_up", labels, 0 if seed == 3 else 1)
        collector = {**labels, "collector": "repeater"}
        add("openhop_prometheus_collector_up", collector, 0 if seed == 3 else 1)
        add("openhop_prometheus_collector_stale_seconds", collector, 600 if seed == 3 else 7)
        add("openhop_prometheus_collector_up", {**labels, "collector": "host"}, 0)
        add("openhop_prometheus_collector_stale_seconds", {**labels, "collector": "host"}, 9999)
        add("openhop_repeater_forwarded_packets_total", labels, seed, counter_rate=seed)
        add("openhop_repeater_rx_packets_total", labels, seed * 1000)
        add("openhop_repeater_crc_errors_total", labels, seed * 10)
        for suffix, value in (
            ("rx_packets", seed * 3),
            ("tx_packets", seed * 2),
            ("egress_transmissions", seed * 5),
        ):
            metric = "openhop_repeater_radio_window_unattributed_" + suffix
            add(metric, {**labels, "window_hours": "24"}, value)
            add(metric, {**labels, "window_hours": "1"}, 9999)
    # Label metadata can retain historical options within the dashboard range.
    # No current sample exists for this formerly healthy exporter.
    old_labels = {"job": "openhop-retired", "instance": "retired:9108"}
    add(PROFILE, {**old_labels, "radio_id": "porch", "radio_type": "modem_tcp"}, 1, current=False)
    add("openhop_repeater_up", old_labels, 1, current=False)
    add(
        "openhop_prometheus_collector_up", {**old_labels, "collector": "repeater"}, 1, current=False
    )
    add(
        "openhop_prometheus_collector_stale_seconds",
        {**old_labels, "collector": "repeater"},
        0,
        current=False,
    )
    return records


def regex_value(values):
    """Model Prometheus datasource default multi/includeAll interpolation.

    Regex escaping is followed by PromQL quoted-string escaping, unlike the
    generic :regex formatter. No custom All value means discovered options.
    https://grafana.com/docs/grafana/latest/visualizations/dashboards/variables/variable-syntax/
    """
    escaped = [re.sub(r"([\\^$*+?.()|\[\]{}])", r"\\\1", value) for value in values]
    regex = escaped[0] if len(escaped) == 1 else "(" + "|".join(escaped) + ")"
    return json.dumps(regex)[1:-1]


def resolve_selections(records, requested):
    profiles = [record["labels"] for record in records if record["metric"] == PROFILE]
    selections, replacements = {}, {}
    for variable in load_dashboard()["templating"]["list"]:
        name = variable["name"]
        options = profiles
        if name in ("instance", "radio"):
            options = [row for row in options if row["job"] in selections["job"]]
        if name == "radio":
            options = [row for row in options if row["instance"] in selections["instance"]]
        label = "radio_id" if name == "radio" else name
        values = requested.get(name, variable["current"]["value"])
        all_selected = values == ["$__all"]
        if all_selected:
            values = sorted({row[label] for row in options})
        selections[name] = values
        replacements[name] = (
            variable["allValue"]
            if all_selected and variable.get("allValue")
            else regex_value(values)
        )
    return selections, replacements


def interpolate(expr, replacements):
    expr = re.sub(r"\$(job|instance|radio)\b", lambda match: replacements[match[1]], expr)
    assert "$" not in expr, f"Unresolved variable in {expr}"
    return expr


def input_series(records):
    series = []
    for record in records:
        value = record["value"]
        if record["counter_rate"] is not None:
            values = "0+" + str(record["counter_rate"] * 60) + "x10"
        elif not record["current"]:
            values = " ".join([str(value)] * 5 + ["stale"] * 6)
        elif (
            record["metric"].endswith("_up")
            and value == 0
            and record["labels"]["instance"] == NODE_B
        ):
            values = " ".join(["1"] * 5 + ["0"] * 6)
        elif record["metric"].endswith("_stale_seconds") and value == 600:
            values = "0 0 0 0 0 300 360 420 480 540 600"
        elif value == 0 or record["metric"].endswith(("_up", "_info", "_total", "_has_data")):
            values = " ".join([str(value)] * 11)
        else:
            # Direct gauge queries must return the current value, including 0,
            # not a derived rate/increase of a rolling or bounded sample.
            values = " ".join(str(value + delta) for delta in (0, 2, 1, 0, 3, 1, 0, 2, 1, 0, 0))
        series.append({"series": labelset(record["metric"], record["labels"]), "values": values})
    return series


def selected_records(records, metric, selections):
    radio_scoped = metric.startswith("openhop_repeater_radio_") and "unattributed" not in metric
    return [
        record
        for record in records
        if (
            record["current"]
            and record["metric"] == metric
            and record["labels"].get("job") in selections["job"]
            and record["labels"].get("instance") in selections["instance"]
            and (not radio_scoped or record["labels"].get("radio_id") in selections["radio"])
            and record["labels"].get("window_hours", "24") == "24"
            and record["labels"].get("stat", "avg") in {"min", "max", "avg"}
            and record["labels"].get("collector", "repeater") == "repeater"
        )
    ]


def build_engine_group(records, requested, state, metadata):
    selections, replacements = resolve_selections(records, requested)
    cases = []
    for metric, (panel, target) in metric_targets().items():
        expected = []
        for record in selected_records(records, metric, selections):
            rate = record["counter_rate"]
            expected.append(
                {
                    "labels": labelset(None if rate is not None else metric, record["labels"]),
                    "value": rate if rate is not None else record["value"],
                }
            )
        expr = interpolate(target["expr"], replacements)
        cases.append({"expr": expr, "eval_time": "10m", "exp_samples": expected})
        metadata.append(
            {
                "state": state,
                "kind": "panel",
                "panel_id": panel["id"],
                "refId": target["refId"],
                "metric": metric,
                "expr": expr,
                "expected_count": len(expected),
                "selections": selections,
            }
        )
    for variable in load_dashboard()["templating"]["list"]:
        # label_values is a Grafana metadata helper, not PromQL. Exercise the
        # exact exported inner selector, grouping only to expose distinct labels.
        match = re.fullmatch(
            r"label_values\((.*),\s*(job|instance|radio_id)\)", variable["query"]["query"]
        )
        assert match
        selector, label = match.groups()
        profiles = [
            record["labels"]
            for record in records
            if record["metric"] == PROFILE and record["current"]
        ]
        if label in ("instance", "radio_id"):
            profiles = [row for row in profiles if row["job"] in selections["job"]]
        if label == "radio_id":
            profiles = [row for row in profiles if row["instance"] in selections["instance"]]
        counts = Counter(row[label] for row in profiles)
        expr = f"count by ({label}) ({interpolate(selector, replacements)})"
        cases.append(
            {
                "expr": expr,
                "eval_time": "10m",
                "exp_samples": [
                    {"labels": labelset(None, {label: value}), "value": count}
                    for value, count in sorted(counts.items())
                ],
            }
        )
        metadata.append(
            {
                "state": state,
                "kind": "discovery",
                "variable": variable["name"],
                "expr": expr,
                "expected_count": len(counts),
            }
        )
    return {"interval": "1m", "input_series": input_series(records), "promql_expr_test": cases}


def find_promtool():
    tool = os.environ.get("PROMTOOL") or shutil.which("promtool")
    if not tool:
        pytest.skip("Set PROMTOOL to run offline real-Prometheus dashboard acceptance")
    assert tool is not None
    assert Path(tool).is_file(), f"PROMTOOL does not exist: {tool}"
    return tool


def test_actual_export_queries_with_the_real_prometheus_engine(evidence_dir):
    tool = find_promtool()
    records = engine_records()
    states = {
        "default-all": {},
        "single": {"job": [MAIN_JOB], "instance": [NODE_A], "radio": ["porch"]},
        "multiple": {"job": [MAIN_JOB], "instance": [NODE_A, NODE_B], "radio": ["porch", "roof"]},
        "special-regex": {
            "job": [SPECIAL_JOB],
            "instance": [SPECIAL_INSTANCE],
            "radio": [SPECIAL_RADIO],
        },
        "missing-readings-and-zero": {"job": [MAIN_JOB], "instance": [NODE_A], "radio": ["roof"]},
        "cached-after-primary-failure": {
            "job": [MAIN_JOB],
            "instance": [NODE_B],
            "radio": ["porch"],
        },
        "historical-options-no-current-data": {
            "job": ["openhop-retired"],
            "instance": ["retired:9108"],
            "radio": ["porch"],
        },
    }
    metadata = []
    groups = [
        build_engine_group(records, requested, state, metadata)
        for state, requested in states.items()
    ]
    unrelated = [record for record in records if record["labels"]["job"] == "unrelated"]
    groups.append(build_engine_group(unrelated, {}, "empty-discovery", metadata))
    document = {"rule_files": [], "evaluation_interval": "1m", "tests": groups}
    fixture = evidence_dir / "dashboard-promql-fixtures.json"
    save_json(fixture, document)  # JSON is also valid YAML; no extra dependency.
    save_json(evidence_dir / "dashboard-engine-cases.json", metadata)
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    version = subprocess.run(
        [tool, "--version"], capture_output=True, text=True, check=True, env=env
    )
    result = subprocess.run(
        [tool, "test", "rules", str(fixture)],
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
        env=env,
    )
    (evidence_dir / "dashboard-promtool.txt").write_text(result.stdout + result.stderr)
    save_json(
        evidence_dir / "dashboard-engine-results.json",
        {
            "command": result.args,
            "returncode": result.returncode,
            "version": version.stdout + version.stderr,
            "dashboard_sha256": hashlib.sha256(DASHBOARD.read_bytes()).hexdigest(),
            "fixture_sha256": hashlib.sha256(fixture.read_bytes()).hexdigest(),
            "selection_states": [*states, "empty-discovery"],
            "query_count": len(metric_targets()),
            "case_count": len(metadata),
            "panel_cases": sum(case["kind"] == "panel" for case in metadata),
            "discovery_cases": sum(case["kind"] == "discovery" for case in metadata),
            "stdout": result.stdout,
            "stderr": result.stderr,
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_engine_fixture_rejects_explicitly_labeled_counterfactual_controls(evidence_dir):
    """Sensitivity controls, NOT claims of defects in a historical export.

    Mutate expressions in scratch fixtures only; never mutate the dashboard.
    Each individual control must produce a behavioral mismatch, not a parse error.
    """
    tool = find_promtool()
    records = engine_records()
    single_b = {"job": [MAIN_JOB], "instance": [NODE_B], "radio": ["porch"]}
    special = {"job": [SPECIAL_JOB], "instance": [SPECIAL_INSTANCE], "radio": [SPECIAL_RADIO]}
    controls = [
        (
            "universal-all",
            "openhop_repeater_radio_window_received_packets",
            {},
            lambda expr: re.sub(r'job=~"(?:[^"\\]|\\.)*"', 'job=~".*"', expr),
        ),
        (
            "collapsed-radio-identity",
            "openhop_repeater_radio_window_received_packets",
            {},
            lambda expr: "sum by (radio_id) (" + expr + ")",
        ),
        (
            "collapsed-combined-job",
            "openhop_repeater_forwarded_packets_total",
            {},
            lambda expr: "sum by (instance) (" + expr + ")",
        ),
        (
            "rated-window-gauge",
            "openhop_repeater_radio_window_received_packets",
            {},
            lambda expr: "rate(" + expr + "[5m])",
        ),
        (
            "fabricated-zero",
            "openhop_repeater_radio_recent_snr_db",
            special,
            lambda expr: expr + " or vector(0)",
        ),
        (
            "historical-healthy",
            "openhop_repeater_up",
            single_b,
            lambda expr: "max_over_time(" + expr + "[10m])",
        ),
        (
            "summed-shared-budget",
            "openhop_repeater_radio_channel_current_airtime_seconds",
            {},
            lambda expr: "sum by (job,instance) (" + expr + ")",
        ),
    ]
    results = []
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    for name, metric, selections, mutate in controls:
        metadata = []
        group = build_engine_group(records, selections, name, metadata)
        index = next(index for index, case in enumerate(metadata) if case.get("metric") == metric)
        case = group["promql_expr_test"][index]
        case["expr"] = mutate(case["expr"])
        group["promql_expr_test"] = [case]
        fixture = evidence_dir / f"dashboard-control-{name}.json"
        save_json(fixture, {"rule_files": [], "evaluation_interval": "1m", "tests": [group]})
        result = subprocess.run(
            [tool, "test", "rules", str(fixture)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            env=env,
        )
        results.append(
            {
                "control": name,
                "expr": case["expr"],
                "returncode": result.returncode,
                "stdout": result.stdout,
                "stderr": result.stderr,
            }
        )
    save_json(evidence_dir / "dashboard-engine-controls.json", results)
    (evidence_dir / "dashboard-engine-controls.txt").write_text(
        "\n".join(item["control"] + "\n" + item["stdout"] + item["stderr"] for item in results)
    )
    for result in results:
        assert result["returncode"] != 0, f"Insensitive control: {result['control']}"
        output = result["stdout"] + result["stderr"]
        assert "parse error" not in output.lower(), output
        assert "got:" in output and "exp:" in output, output
