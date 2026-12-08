"""Additive per-radio metrics; never split or relabel legacy node totals."""

from __future__ import annotations

import math
from collections.abc import Iterable
from statistics import fmean
from typing import Any

from ..model import MetricSample

PREFIX = "openhop_repeater_radio_"


def _id(value: Any) -> str | None:
    # Preserve identity exactly. Truncation/normalization can merge two radios.
    return value if isinstance(value, str) and value.strip() else None


def _rows(value: Any) -> Iterable[dict[str, Any]]:
    if isinstance(value, list):
        yield from (row for row in value if isinstance(row, dict))


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


class RadioMetrics:
    """A collection-local view of the IDs declared by the primary stats API."""

    def __init__(self, stats: dict[str, Any]):
        stack = stats.get("radio_stack")
        stack = stack if isinstance(stack, dict) else {}
        profiles = stats.get("radio_profiles", stack.get("radio_profiles"))
        ids = stack.get("radio_ids")
        if not isinstance(ids, list):
            ids = [row.get("radio_id") for row in _rows(profiles)]
        self.ids = tuple(dict.fromkeys(radio_id for raw in ids if (radio_id := _id(raw))))
        self.profiles = self.rows(profiles)

    def rows(self, value: Any) -> list[dict[str, Any]]:
        """Ignore unknown IDs and duplicate rows instead of emitting collisions."""
        selected = {}
        for row in _rows(value):
            radio_id = _id(row.get("radio_id"))
            if radio_id in self.ids and radio_id not in selected:
                selected[radio_id] = row
        return list(selected.values())

    @staticmethod
    def append(
        metrics: list[MetricSample],
        suffix: str,
        help_text: str,
        value: Any,
        labels: dict[str, str],
        scale: float = 1.0,
        *,
        nonnegative: bool = False,
    ) -> None:
        number = _number(value)
        if number is None or (nonnegative and number < 0):
            return
        number *= scale
        if math.isfinite(number):
            metrics.append(
                MetricSample(
                    PREFIX + suffix, help_text, "gauge", number, labels=labels, collector="repeater"
                )
            )

    def collect_stats(self, stats: dict[str, Any], metrics: list[MetricSample]) -> None:
        profiles = {row["radio_id"]: row for row in self.profiles}
        stack = stats.get("radio_stack")
        default = stack.get("default_radio") if isinstance(stack, dict) else None
        for radio_id in self.ids:
            radio_type = profiles.get(radio_id, {}).get("radio_type")
            metrics.append(
                MetricSample(
                    PREFIX + "profile_info",
                    "Configured radio identity and backend type, not hardware readback.",
                    "info",
                    labels={
                        "radio_id": radio_id,
                        "radio_type": radio_type if isinstance(radio_type, str) else "",
                    },
                    collector="repeater",
                )
            )
            labels = {"radio_id": radio_id}
            if default in self.ids:
                self.append(
                    metrics,
                    "is_default",
                    "Whether this is the configured default radio.",
                    int(radio_id == default),
                    labels,
                )
            for key, suffix, unit in (
                ("frequency_hz", "frequency_hertz", "Hz"),
                ("bandwidth_hz", "bandwidth_hertz", "Hz"),
                ("spreading_factor", "spreading_factor", "spreading factor"),
                ("coding_rate", "coding_rate", "coding rate denominator"),
                ("preamble_length", "preamble_symbols", "symbols"),
                ("tx_power", "tx_power_dbm", "dBm"),
            ):
                self.append(
                    metrics,
                    "configured_" + suffix,
                    f"Configured radio {key} in {unit}, not hardware readback.",
                    profiles.get(radio_id, {}).get(key),
                    labels,
                )
        noise_rows = self.rows(stats.get("noise_floor_radios"))
        budget_rows = self.rows(stats.get("airtime_radios"))
        if len(self.ids) == 1 and default == self.ids[0]:
            # Only a single identified default makes scalar attribution unambiguous.
            if not noise_rows:
                noise_rows = [
                    {"radio_id": default, "noise_floor_dbm": stats.get("noise_floor_dbm")}
                ]
            if not budget_rows:
                budget_rows = [{**stats, "radio_id": default}]
        for row in noise_rows:
            self.append(
                metrics,
                "noise_floor_dbm",
                "Cached noise floor for this radio in dBm; source measurement age is unknown.",
                row.get("noise_floor_dbm"),
                {"radio_id": row["radio_id"]},
            )
        for row in budget_rows:
            for key, suffix, scale in (
                ("current_airtime_ms", "current_airtime_seconds", 0.001),
                ("max_airtime_ms", "max_airtime_seconds", 0.001),
                ("utilization_percent", "utilization_percent", 1.0),
            ):
                self.append(
                    metrics,
                    "channel_" + suffix,
                    f"Channel duty-budget {suffix}; may be shared by radios, never sum across radios.",
                    row.get(key),
                    {"radio_id": row["radio_id"]},
                    scale,
                    nonnegative=True,
                )

    def collect_packet_stats(self, payload: dict[str, Any], metrics: list[MetricSample]) -> None:
        for row in self.rows(payload.get("radios")):
            labels = {"radio_id": row["radio_id"], "window_hours": "24"}
            for key, suffix, meaning in (
                ("received", "received_packets", "RX records, including duplicates"),
                (
                    "transmissions",
                    "packet_transmissions",
                    "successful packet-row egresses, not all redundancy copies",
                ),
                ("duplicates", "duplicate_packets", "duplicate RX records"),
                (
                    "dropped",
                    "not_forwarded_packets",
                    "RX records not forwarded, including consumed packets",
                ),
                ("avg_rssi", "rssi_dbm", "average received RSSI in dBm"),
                ("avg_snr", "snr_db", "average received SNR in dB"),
            ):
                self.append(
                    metrics,
                    "window_" + suffix,
                    f"Per-radio {meaning} in the packet_stats rolling window.",
                    row.get(key),
                    labels,
                    nonnegative=not key.startswith("avg_"),
                )
        for direction in ("rx", "tx"):
            self.append(
                metrics,
                f"window_unattributed_{direction}_packets",
                f"Packet_stats {direction.upper()} observations without an identified active radio.",
                payload.get(f"unattributed_{direction}_count"),
                {"window_hours": "24"},
                nonnegative=True,
            )

    def collect_lbt(self, payload: dict[str, Any], metrics: list[MetricSample]) -> None:
        # Unlike packet-row TX IDs, packet_egress includes failures and redundancy.
        for row in self.rows(payload.get("radios")):
            summary = row.get("summary")
            if not isinstance(summary, dict):
                continue
            labels = {"radio_id": row["radio_id"], "window_hours": "24"}
            for key, suffix in (
                ("total_transmissions", "egress_transmissions"),
                ("failed_transmissions", "egress_failed_transmissions"),
                ("total_attempts", "lbt_attempts"),
                ("retry_packets", "lbt_retry_packets"),
                ("retry_rate_pct", "lbt_retry_rate_percent"),
                ("first_attempt_success_rate_pct", "lbt_first_attempt_success_rate_percent"),
                ("avg_attempts", "lbt_avg_attempts"),
                ("p95_attempts", "lbt_p95_attempts"),
                ("busy_channel_events", "lbt_busy_channel_events"),
            ):
                self.append(
                    metrics,
                    "window_" + suffix,
                    f"Per-radio {suffix} from recorded physical-egress outcomes in the LBT window.",
                    summary.get(key),
                    labels,
                    nonnegative=True,
                )
            total = _number(summary.get("total_transmissions"))
            failed = _number(summary.get("failed_transmissions"))
            if total is not None and failed is not None and 0 <= failed <= total:
                self.append(
                    metrics,
                    "window_egress_successful_transmissions",
                    "Successful recorded physical-egress outcomes, including redundancy; not delivery acknowledgements.",
                    total - failed,
                    labels,
                )
            has_data = summary.get("has_lbt_data")
            if isinstance(has_data, bool):
                self.append(
                    metrics,
                    "window_lbt_has_data",
                    "Whether this radio has recorded LBT outcomes in the rolling window.",
                    int(has_data),
                    labels,
                )
        self.append(
            metrics,
            "window_unattributed_egress_transmissions",
            "Recorded physical-egress outcomes without an identified active radio in the LBT window.",
            payload.get("unattributed_transmissions"),
            {"window_hours": "24"},
            nonnegative=True,
        )

    def collect_recent(self, stats: dict[str, Any], metrics: list[MetricSample]) -> None:
        if not isinstance(stats.get("recent_packets"), list):
            return
        received: dict[str, list[dict[str, Any]]] = {rid: [] for rid in self.ids}
        transmitted = dict.fromkeys(self.ids, 0)
        for packet in _rows(stats["recent_packets"]):
            ingress = _id(packet.get("rx_radio_id"))
            if ingress in received:
                received[ingress].append(packet)
            if packet.get("transmitted") is not True:
                continue
            egress = packet.get("tx_radio_ids")
            if not isinstance(egress, list) or not egress:
                egress = [packet.get("tx_radio_id")]
            for rid in {_id(value) for value in egress}:
                if rid in transmitted:
                    transmitted[rid] += 1
        for rid, packets in received.items():
            labels = {"radio_id": rid}
            for suffix, value in (
                ("rx_packets", len(packets)),
                ("tx_packets", transmitted[rid]),
                ("duplicate_packets", sum(p.get("is_duplicate") is True for p in packets)),
            ):
                self.append(
                    metrics,
                    "recent_" + suffix,
                    f"Attributed {suffix} in the bounded recent parent-record sample, not a cumulative counter.",
                    value,
                    labels,
                )
            for key, suffix in (("rssi", "rssi_dbm"), ("snr", "snr_db")):
                values = [n for p in packets if (n := _number(p.get(key))) is not None]
                if values:
                    for stat, value in (
                        ("min", min(values)),
                        ("max", max(values)),
                        ("avg", fmean(values)),
                    ):
                        self.append(
                            metrics,
                            "recent_" + suffix,
                            f"Received {key.upper()} in the bounded attributed parent-record sample.",
                            value,
                            {**labels, "stat": stat},
                        )
            timed = [
                (ts, p)
                for p in packets
                if (ts := _number(p.get("timestamp"))) is not None and ts >= 0
            ]
            if timed:
                timestamp, latest = max(timed, key=lambda entry: entry[0])
                self.append(
                    metrics,
                    "last_rx_timestamp_seconds",
                    "Unix timestamp of the latest attributed RX parent record in the bounded sample.",
                    timestamp,
                    labels,
                )
                for key, suffix in (("rssi", "rssi_dbm"), ("snr", "snr_db")):
                    self.append(
                        metrics,
                        "last_rx_" + suffix,
                        f"Received {key.upper()} of the latest attributed RX record; absent if that record has none.",
                        latest.get(key),
                        labels,
                    )
