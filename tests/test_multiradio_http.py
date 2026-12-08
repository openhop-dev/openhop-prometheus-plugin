"""Loopback transport acceptance; synthetic API only, never a hardware daemon."""

import json
import threading
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from test_multiradio import stats_payload

from openhop_prometheus_plugin.config import load_config
from openhop_prometheus_plugin.http_server import MetricsHTTPServer
from openhop_prometheus_plugin.manager import CollectionManager
from openhop_prometheus_plugin.state import MetricsState


def test_background_http_collection_scrapes_and_radio_removal(tmp_path):
    stats = stats_payload()
    window = {
        "radios": [
            {"radio_id": "porch", "received": 10, "avg_rssi": -50.5},
            {"radio_id": "roof", "received": 5, "avg_rssi": -100.25},
        ]
    }
    state = MetricsState("test")
    state.set_running(True)
    manager = CollectionManager(state)
    hold = threading.Event()
    entered = threading.Event()
    release = threading.Event()
    requests_seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            assert self.headers.get("X-API-Key") == "synthetic-only"
            path = urlsplit(self.path).path
            requests_seen.append(path)
            if path == "/api/stats":
                if hold.is_set():
                    entered.set()
                    assert release.wait(5), "test did not release held API response"
                payload = stats
            elif path == "/api/packet_stats":
                if hold.is_set():
                    self.send_error(503)
                    return
                payload = {"success": True, "data": window}
            else:
                payload = {"success": True, "data": {}}
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    api = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    api_thread = threading.Thread(target=api.serve_forever, daemon=True)
    api_thread.start()
    config = replace(
        load_config(tmp_path),
        port=0,
        repeater_port=api.server_port,
        repeater_api_token="synthetic-only",
        collection_timeout_seconds=8,
    )
    metrics = MetricsHTTPServer(config, state)
    metrics.start()

    def scrape():
        with urllib.request.urlopen(
            f"http://127.0.0.1:{metrics.address[1]}/metrics", timeout=2
        ) as response:
            assert response.status == 200
            return response.read().decode()

    try:
        results = manager.collect_once(config)
        assert all(result.ok for result in results)
        before = scrape()
        assert (
            'openhop_repeater_radio_window_received_packets{radio_id="porch",window_hours="24"} 10.0'
            in before
        )
        assert (
            'openhop_repeater_radio_window_received_packets{radio_id="roof",window_hours="24"} 5.0'
            in before
        )
        assert 'openhop_repeater_radio_noise_floor_dbm{radio_id="roof"} -111.25' in before
        assert "synthetic-only" not in before
        hold.set()
        with ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(manager.collect_once, config)
            try:
                assert entered.wait(3)
                count = len(requests_seen)
                assert (
                    'radio_id="porch"' in scrape()
                )  # snapshot still usable during blocked collection
                assert len(requests_seen) == count  # scrapes never fetch the API
                stats["radio_stack"]["radio_ids"] = ["roof"]
                stats["radio_stack"]["default_radio"] = "roof"
                stats["noise_floor_radios"] = []
                stats.pop("noise_floor_dbm")
            finally:
                release.set()
            assert all(result.ok for result in pending.result(timeout=10))
        after = scrape()
        assert 'radio_id="porch"' not in after
        assert "openhop_repeater_radio_noise_floor_dbm" not in after
        assert "openhop_repeater_radio_window_received_packets" not in after
        assert 'openhop_repeater_api_endpoint_up{endpoint="packet_stats"} 0.0' in after
        assert "openhop_repeater_rx_packets_total 20.0" in after
        assert requests_seen.count("/api/stats") == 2
    finally:
        release.set()
        metrics.stop()
        api.shutdown()
        api.server_close()
        api_thread.join(timeout=3)
