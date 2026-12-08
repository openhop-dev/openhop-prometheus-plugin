"""Producer-shaped fixtures: anonymized IDs, real API types, synthetic values."""

import json
from urllib.parse import urlsplit

import pytest
from prometheus_client import CollectorRegistry, generate_latest
from prometheus_client.parser import text_string_to_metric_families

from openhop_prometheus_plugin.collectors.repeater import RepeaterCollector
from openhop_prometheus_plugin.config import load_config
from openhop_prometheus_plugin.metrics import SnapshotCollector
from openhop_prometheus_plugin.state import MetricsState


class Response:
    status_code = 200

    def __init__(self, payload):
        self.payload = payload
        self.content = json.dumps(payload).encode()

    def json(self):
        return self.payload


def stats_payload():
    return {
        "rx_count": 20,
        "forwarded_count": 5,
        "noise_floor_dbm": -90.5,
        "crc_error_count": 7,
        "radio_status": "ok",
        "radio_type": "multi",
        "radio_stack": {
            "mode": "multi",
            "radio_ids": ["porch", "roof"],
            "default_radio": "porch",
            "tx_mode": "bridge",
            "fabric": True,
        },
        "radio_profiles": [
            {
                "radio_id": "porch",
                "radio_type": "modem_tcp",
                "frequency_hz": 910525000,
                "bandwidth_hz": 62500,
                "spreading_factor": 7,
                "coding_rate": 5,
                "preamble_length": 16,
                "tx_power": 22,
            },
            {
                "radio_id": "roof",
                "radio_type": "modem_usb",
                "frequency_hz": 910525000,
                "bandwidth_hz": 62500,
                "spreading_factor": 7,
                "coding_rate": 5,
                "preamble_length": 16,
                "tx_power": 17,
            },
        ],
        "noise_floor_radios": [
            {"radio_id": "porch", "noise_floor_dbm": -90.5},
            {"radio_id": "roof", "noise_floor_dbm": -111.25},
        ],
        "recent_packets": [],
    }


def collect(monkeypatch, tmp_path, stats=None, packet_stats=None, lbt=None):
    payloads = {
        "/api/stats": stats_payload() if stats is None else stats,
        "/api/packet_stats": {"success": True, "data": packet_stats or {}},
        "/api/lbt_diagnostics": {"success": True, "data": lbt or {}},
    }
    monkeypatch.setattr(
        "openhop_prometheus_plugin.collectors.repeater.requests.get",
        lambda url, **kwargs: Response(payloads.get(urlsplit(url).path, {})),
    )
    result = RepeaterCollector(load_config(tmp_path)).collect_safe()
    assert result.ok, result.error
    return result


def samples(result, name):
    return [m for m in result.metrics if m.name == name]


def radio_values(result, name):
    return {m.labels["radio_id"]: m.value for m in samples(result, name)}


def exposition(result):
    state = MetricsState("test")
    state.update_collector(result)
    registry = CollectorRegistry(auto_describe=False)
    registry.register(SnapshotCollector(state))
    return generate_latest(registry).decode()


def test_independent_radio_metadata_and_noise_preserve_legacy_metrics(monkeypatch, tmp_path):
    result = collect(monkeypatch, tmp_path)
    assert radio_values(result, "openhop_repeater_radio_noise_floor_dbm") == {
        "porch": -90.5,
        "roof": -111.25,
    }
    profiles = samples(result, "openhop_repeater_radio_profile_info")
    assert [m.labels for m in profiles] == [
        {"radio_id": "porch", "radio_type": "modem_tcp"},
        {"radio_id": "roof", "radio_type": "modem_usb"},
    ]
    legacy = {m.name: m for m in result.metrics if not m.labels}
    assert legacy["openhop_repeater_rx_packets_total"].value == 20
    assert legacy["openhop_repeater_forwarded_packets_total"].value == 5
    assert legacy["openhop_repeater_noise_floor_dbm"].value == -90.5
    assert legacy["openhop_repeater_crc_errors_total"].value == 7
    assert "radio_id" not in samples(result, "openhop_repeater_radio_info")[0].labels
    text = exposition(result)
    assert 'openhop_repeater_radio_profile_info{radio_id="roof",radio_type="modem_usb"} 1.0' in text
    assert "# TYPE openhop_repeater_radio_noise_floor_dbm gauge" in text


def test_configured_profiles_and_shared_budget_are_not_physical_airtime_totals(
    monkeypatch, tmp_path
):
    stats = stats_payload()
    budget = {
        "current_airtime_ms": 1200.5,
        "max_airtime_ms": 3600,
        "utilization_percent": 33.3472222222,
        "total_airtime_ms": 99000,
        "total_rx_airtime_ms": 888000,
    }
    stats["airtime_radios"] = [{"radio_id": rid, **budget} for rid in ("porch", "roof")]
    stats["total_airtime_ms"] = 99000
    result = collect(monkeypatch, tmp_path, stats)
    assert radio_values(result, "openhop_repeater_radio_channel_current_airtime_seconds") == {
        rid: budget["current_airtime_ms"] * 0.001 for rid in ("porch", "roof")
    }
    for field, suffix in {
        "frequency_hz": "configured_frequency_hertz",
        "bandwidth_hz": "configured_bandwidth_hertz",
        "spreading_factor": "configured_spreading_factor",
        "coding_rate": "configured_coding_rate",
        "preamble_length": "configured_preamble_symbols",
        "tx_power": "configured_tx_power_dbm",
    }.items():
        assert radio_values(result, "openhop_repeater_radio_" + suffix) == {
            p["radio_id"]: p[field] for p in stats["radio_profiles"]
        }
    assert radio_values(result, "openhop_repeater_radio_is_default") == {"porch": 1, "roof": 0}
    assert radio_values(result, "openhop_repeater_radio_channel_max_airtime_seconds") == {
        rid: budget["max_airtime_ms"] * 0.001 for rid in ("porch", "roof")
    }
    assert radio_values(result, "openhop_repeater_radio_channel_utilization_percent") == {
        rid: budget["utilization_percent"] for rid in ("porch", "roof")
    }
    assert all(
        m.kind == "gauge"
        for m in result.metrics
        if m.name.startswith("openhop_repeater_radio_channel_")
    )
    assert not any(m.name.endswith("_total") and "radio_id" in m.labels for m in result.metrics)
    legacy = samples(result, "openhop_repeater_airtime_seconds_total")
    assert legacy[0].value == stats["total_airtime_ms"] * 0.001


def test_packet_window_traffic_stays_separate_from_logical_forwarding(monkeypatch, tmp_path):
    window = {
        "total_packets": 10,
        "transmitted_packets": 3,
        "radios": [
            {
                "radio_id": "porch",
                "received": 8,
                "transmissions": 4,
                "duplicates": 2,
                "dropped": 6,
                "avg_rssi": -48.5,
                "avg_snr": 6.5,
            },
            {
                "radio_id": "roof",
                "received": 2,
                "transmissions": 1,
                "duplicates": 0,
                "dropped": 1,
                "avg_rssi": -101.25,
                "avg_snr": -2.25,
            },
        ],
        "unattributed_rx_count": 2,
        "unattributed_tx_count": 1,
    }
    result = collect(monkeypatch, tmp_path, packet_stats=window)
    for key, suffix in {
        "received": "received_packets",
        "transmissions": "packet_transmissions",
        "duplicates": "duplicate_packets",
        "dropped": "not_forwarded_packets",
        "avg_rssi": "rssi_dbm",
        "avg_snr": "snr_db",
    }.items():
        found = samples(result, "openhop_repeater_radio_window_" + suffix)
        assert {m.labels["radio_id"]: m.value for m in found} == {
            row["radio_id"]: row[key] for row in window["radios"]
        }
        assert all(m.kind == "gauge" and m.labels["window_hours"] == "24" for m in found)
    assert samples(result, "openhop_repeater_radio_window_unattributed_rx_packets")[0].value == 2
    assert samples(result, "openhop_repeater_radio_window_unattributed_tx_packets")[0].value == 1
    assert samples(result, "openhop_repeater_window_transmitted_packets")[0].value == 3
    assert samples(result, "openhop_repeater_forwarded_packets_total")[0].value == 5
    assert not any(m.kind == "counter" and "radio_id" in m.labels for m in result.metrics)


def test_physical_egress_outcomes_include_fanout_redundancy_and_failures(monkeypatch, tmp_path):
    lbt = {
        "start_time": 1796600000,
        "end_time": 1796686400,
        "summary": {"total_transmissions": 3},
        "radios": [
            {
                "radio_id": "porch",
                "summary": {
                    "total_transmissions": 6,
                    "failed_transmissions": 1,
                    "total_attempts": 9,
                    "retry_packets": 2,
                    "retry_rate_pct": 33.333333333,
                    "first_attempt_success_rate_pct": 50.0,
                    "avg_attempts": 1.5,
                    "p95_attempts": 3.0,
                    "busy_channel_events": 2,
                    "has_lbt_data": True,
                },
            },
            {
                "radio_id": "roof",
                "summary": {
                    "total_transmissions": 4,
                    "failed_transmissions": 2,
                    "total_attempts": 8,
                    "retry_packets": 3,
                    "retry_rate_pct": 75.0,
                    "first_attempt_success_rate_pct": 25.0,
                    "avg_attempts": 2.0,
                    "p95_attempts": 4.0,
                    "busy_channel_events": 3,
                    "has_lbt_data": True,
                },
            },
        ],
        "unattributed_transmissions": 1,
    }
    result = collect(monkeypatch, tmp_path, lbt=lbt)
    for key, suffix in {
        "total_transmissions": "egress_transmissions",
        "failed_transmissions": "egress_failed_transmissions",
        "total_attempts": "lbt_attempts",
        "retry_packets": "lbt_retry_packets",
        "retry_rate_pct": "lbt_retry_rate_percent",
        "first_attempt_success_rate_pct": "lbt_first_attempt_success_rate_percent",
        "avg_attempts": "lbt_avg_attempts",
        "p95_attempts": "lbt_p95_attempts",
        "busy_channel_events": "lbt_busy_channel_events",
    }.items():
        found = samples(result, "openhop_repeater_radio_window_" + suffix)
        assert {m.labels["radio_id"]: m.value for m in found} == {
            row["radio_id"]: row["summary"][key] for row in lbt["radios"]
        }
        assert all(m.kind == "gauge" and m.labels["window_hours"] == "24" for m in found)
    assert radio_values(
        result, "openhop_repeater_radio_window_egress_successful_transmissions"
    ) == {
        r["radio_id"]: r["summary"]["total_transmissions"] - r["summary"]["failed_transmissions"]
        for r in lbt["radios"]
    }
    assert radio_values(result, "openhop_repeater_radio_window_lbt_has_data") == {
        "porch": 1,
        "roof": 1,
    }
    assert (
        samples(result, "openhop_repeater_radio_window_unattributed_egress_transmissions")[0].value
        == 1
    )
    assert samples(result, "openhop_repeater_lbt_total_transmissions")[0].value == 3


def test_recent_samples_attribute_ingress_and_successful_fanout_without_origin_signal(
    monkeypatch, tmp_path
):
    stats = stats_payload()
    stats["recent_packets"] = [
        {
            "timestamp": 1796700001.25,
            "rx_radio_id": "porch",
            "rssi": -60,
            "snr": 3.0,
            "transmitted": True,
            "tx_radio_ids": ["porch", "roof", "roof"],
            "duplicates": [{"rx_radio_id": "roof", "rssi": -20}],
        },
        {
            "timestamp": 1796700002.75,
            "rx_radio_id": "roof",
            "rssi": -110,
            "snr": -5.0,
            "transmitted": False,
            "is_duplicate": True,
        },
        {
            "timestamp": 1796700003.875,
            "rx_radio_id": "porch",
            "rssi": None,
            "snr": 0.0,
            "transmitted": True,
            "tx_radio_ids": None,
            "tx_radio_id": "roof",
        },
        {
            "timestamp": 1796700004.5,
            "rx_radio_id": None,
            "rssi": 0,
            "snr": 0.0,
            "transmitted": True,
            "tx_radio_ids": ["porch", "roof"],
        },
        {
            "timestamp": 1796700005.0,
            "rx_radio_id": "unknown",
            "rssi": 20,
            "snr": 20.0,
            "transmitted": False,
        },
        {
            "timestamp": 1796700006.125,
            "rx_radio_id": "roof",
            "rssi": -100,
            "snr": None,
            "transmitted": False,
            "tx_radio_ids": ["porch"],
        },
    ]
    result = collect(monkeypatch, tmp_path, stats)
    assert radio_values(result, "openhop_repeater_radio_recent_rx_packets") == {
        "porch": 2,
        "roof": 2,
    }
    assert radio_values(result, "openhop_repeater_radio_recent_tx_packets") == {
        "porch": 2,
        "roof": 3,
    }
    assert radio_values(result, "openhop_repeater_radio_recent_duplicate_packets") == {
        "porch": 0,
        "roof": 1,
    }
    assert {
        (m.labels["radio_id"], m.labels["stat"]): m.value
        for m in samples(result, "openhop_repeater_radio_recent_rssi_dbm")
    } == {
        ("porch", "min"): -60,
        ("porch", "max"): -60,
        ("porch", "avg"): -60,
        ("roof", "min"): -110,
        ("roof", "max"): -100,
        ("roof", "avg"): (-110 - 100) / 2,
    }
    assert radio_values(result, "openhop_repeater_radio_last_rx_timestamp_seconds") == {
        "porch": 1796700003.875,
        "roof": 1796700006.125,
    }
    # Do not pair an older signal with the latest record's timestamp.
    assert radio_values(result, "openhop_repeater_radio_last_rx_rssi_dbm") == {"roof": -100}
    assert radio_values(result, "openhop_repeater_radio_last_rx_snr_db") == {"porch": 0}
    assert all(
        m.kind == "gauge" for m in result.metrics if "radio_id" in m.labels and m.kind != "info"
    )


def test_single_radio_scalar_measurements_have_unambiguous_attribution(monkeypatch, tmp_path):
    stats = {
        "radio_stack": {"radio_ids": ["radio0"], "default_radio": "radio0"},
        "rx_count": 123,
        "noise_floor_dbm": -100.25,
        "current_airtime_ms": 250,
        "max_airtime_ms": 3600,
        "utilization_percent": 5,
        "recent_packets": [
            {
                "rx_radio_id": "radio0",
                "timestamp": 1796700000.125,
                "rssi": -75,
                "snr": 0.0,
                "transmitted": False,
            }
        ],
    }
    result = collect(monkeypatch, tmp_path, stats)
    assert radio_values(result, "openhop_repeater_radio_noise_floor_dbm") == {"radio0": -100.25}
    assert radio_values(result, "openhop_repeater_radio_channel_current_airtime_seconds") == {
        "radio0": 250 * 0.001
    }
    assert radio_values(result, "openhop_repeater_radio_recent_rx_packets") == {"radio0": 1}
    assert samples(result, "openhop_repeater_rx_packets_total")[0].value == 123


@pytest.mark.parametrize("value", [None, "-100", True, float("nan"), float("inf")])
def test_unavailable_radio_readings_are_absent_not_zero(monkeypatch, tmp_path, value):
    stats = stats_payload()
    stats["noise_floor_radios"][0]["noise_floor_dbm"] = value
    stats["noise_floor_radios"].pop()
    result = collect(
        monkeypatch,
        tmp_path,
        stats,
        packet_stats={
            "radios": [{"radio_id": "roof", "received": 0, "avg_rssi": value, "avg_snr": None}],
        },
    )
    assert not samples(result, "openhop_repeater_radio_noise_floor_dbm")
    assert not samples(result, "openhop_repeater_radio_window_rssi_dbm")
    assert not samples(result, "openhop_repeater_radio_window_snr_db")
    assert radio_values(result, "openhop_repeater_radio_window_received_packets") == {"roof": 0}


def test_unknown_ids_duplicates_and_reordering_do_not_merge_or_repeat_series(monkeypatch, tmp_path):
    stats = stats_payload()
    stats["radio_stack"]["radio_ids"] = ["roof", "porch", "roof", None, {}, True]
    stats["noise_floor_radios"] += [
        {"radio_id": "roof", "noise_floor_dbm": -1},
        {"radio_id": "removed", "noise_floor_dbm": -10},
        {"radio_id": ["porch"], "noise_floor_dbm": -20},
    ]
    result = collect(monkeypatch, tmp_path, stats)
    assert radio_values(result, "openhop_repeater_radio_noise_floor_dbm") == {
        "porch": -90.5,
        "roof": -111.25,
    }
    keys = [(m.name, tuple(sorted(m.labels.items()))) for m in result.metrics]
    assert len(keys) == len(set(keys))
    stats["radio_stack"]["radio_ids"] = ["roof"]
    updated = collect(monkeypatch, tmp_path, stats)
    assert radio_values(updated, "openhop_repeater_radio_noise_floor_dbm") == {"roof": -111.25}


def test_negative_window_counts_and_inconsistent_success_are_omitted(monkeypatch, tmp_path):
    result = collect(
        monkeypatch,
        tmp_path,
        packet_stats={"radios": [{"radio_id": "roof", "received": -1, "avg_rssi": -110}]},
        lbt={
            "radios": [
                {
                    "radio_id": "roof",
                    "summary": {
                        "total_transmissions": 1,
                        "failed_transmissions": 2,
                        "total_attempts": -5,
                    },
                }
            ]
        },
    )
    assert not samples(result, "openhop_repeater_radio_window_received_packets")
    assert not samples(result, "openhop_repeater_radio_window_lbt_attempts")
    assert not samples(result, "openhop_repeater_radio_window_egress_successful_transmissions")
    assert radio_values(result, "openhop_repeater_radio_window_rssi_dbm") == {"roof": -110}


def test_old_api_without_radio_contract_keeps_legacy_metrics(monkeypatch, tmp_path):
    result = collect(monkeypatch, tmp_path, {"rx_count": 123, "noise_floor_dbm": -101.5})
    assert samples(result, "openhop_repeater_rx_packets_total")[0].value == 123
    assert samples(result, "openhop_repeater_noise_floor_dbm")[0].value == -101.5
    assert not any("radio_id" in m.labels for m in result.metrics)


def test_unwrapped_single_radio_null_ids_do_not_invent_attribution(monkeypatch, tmp_path):
    stats = {
        "radio_stack": {"radio_ids": ["radio0"], "default_radio": "radio0"},
        "rx_count": 123,
        "recent_packets": [
            {
                "rx_radio_id": None,
                "tx_radio_id": None,
                "tx_radio_ids": None,
                "timestamp": 1796700000.125,
                "rssi": -75,
                "snr": 4.5,
                "transmitted": True,
                "is_duplicate": True,
            }
        ],
    }
    result = collect(monkeypatch, tmp_path, stats)
    # These are counts of explicitly attributed records, not physical traffic totals.
    for suffix in ("rx_packets", "tx_packets", "duplicate_packets"):
        assert radio_values(result, "openhop_repeater_radio_recent_" + suffix) == {"radio0": 0}
    assert not samples(result, "openhop_repeater_radio_recent_rssi_dbm")
    assert not samples(result, "openhop_repeater_radio_last_rx_timestamp_seconds")
    assert samples(result, "openhop_repeater_rx_packets_total")[0].value == 123


def test_profile_metadata_fallback_and_literal_ids_are_preserved(monkeypatch, tmp_path):
    stats = stats_payload()
    stats.pop("radio_stack")
    literal_id = 'Radio."A\\B\n'
    stats["radio_profiles"][0]["radio_id"] = literal_id
    stats["noise_floor_radios"][0]["radio_id"] = literal_id
    stats["noise_floor_radios"][0]["noise_floor_dbm"] = 0
    result = collect(monkeypatch, tmp_path, stats)
    assert radio_values(result, "openhop_repeater_radio_noise_floor_dbm")[literal_id] == 0
    emitted = [
        s
        for family in text_string_to_metric_families(exposition(result))
        for s in family.samples
        if s.name == "openhop_repeater_radio_noise_floor_dbm"
    ]
    assert {s.labels["radio_id"] for s in emitted} == {literal_id, "roof"}
