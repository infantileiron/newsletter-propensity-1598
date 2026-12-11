import http.client
import json
from threading import Thread
from urllib.parse import urlencode

from app.access import Actor
from app.callbacks import scenario
from app.http_api import create_server
from tests.support import CatalogCase

VIEW_TOKEN = "fixture-callback-viewer-local-001"
EDIT_TOKEN = "fixture-callback-editor-local-002"
PUBLISH_TOKEN = "fixture-callback-publisher-local-003"


class CallbackHttpTests(CatalogCase):
    def setUp(self):
        super().setUp()
        tokens = {
            VIEW_TOKEN: Actor("http-callback-viewer", "viewer"),
            EDIT_TOKEN: Actor("http-callback-editor", "editor"),
            PUBLISH_TOKEN: Actor("http-callback-publisher", "publisher"),
        }
        self.server = create_server(("127.0.0.1", 0), self.catalog, tokens)
        self.thread = Thread(target=self.server.serve_forever,
                             kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)
        self.catalog.callback_seed(Actor("http-callback-editor", "editor"))

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)

    def request(self, verb, path, token=None, body=None, key=None):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if key is not None:
            headers["Idempotency-Key"] = key
        client = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            client.request(verb, path, json.dumps(body) if body is not None else None, headers)
            response = client.getresponse()
            raw = response.read()
            return response.status, json.loads(raw)
        finally:
            client.close()

    def north_path(self, **overrides):
        params = {
            "edition_id": scenario.NORTH_EDITION,
            "day": scenario.QUERY_DAY,
            "market": scenario.MARKET,
            "location": scenario.NORTH_LOCATION,
        }
        params.update(overrides)
        return "/v1/callback/summary?" + urlencode(params)

    def test_summary_requires_auth_and_returns_initial_story_counts(self):
        status, _ = self.request("GET", self.north_path())
        self.assertEqual(status, 401)

        status, body = self.request("GET", self.north_path(), VIEW_TOKEN)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["callback_reader_count"], 20)
        self.assertEqual(body["clicked_callback_reader_count"], 10)
        self.assertEqual(body["trialing_reader_count"], 1200)
        self.assertEqual(body["card_term_source"], "printed_card_snapshot")

        status, bad = self.request("GET", self.north_path(day="not-a-day"), VIEW_TOKEN)
        self.assertEqual(status, 400)
        self.assertIn("error", bad)

    def test_late_click_http_retry_and_roster_end_to_end(self):
        status, first = self.request(
            "POST", "/v1/callback/clicks", VIEW_TOKEN,
            scenario.LATE_NORTH_CLICK, key="http-late-click-key")
        self.assertEqual(status, 200, first)
        self.assertTrue(first["recorded"])

        status, replay = self.request(
            "POST", "/v1/callback/clicks", VIEW_TOKEN,
            scenario.LATE_NORTH_CLICK, key="http-late-click-key")
        self.assertEqual(status, 200, replay)
        self.assertEqual(replay, first)

        status, summary = self.request("GET", self.north_path(), VIEW_TOKEN)
        self.assertEqual(status, 200, summary)
        self.assertEqual(summary["callback_reader_count"], 20)
        self.assertEqual(summary["clicked_callback_reader_count"], 11)

        status, roster = self.request(
            "POST", "/v1/callback/roster", VIEW_TOKEN, scenario.station_query())
        self.assertEqual(status, 200, roster)
        self.assertEqual(roster["callback_reader_count"], 1)
        entry = roster["roster"][0]
        self.assertEqual(entry["reader_id"], "R-STATION-1")
        self.assertEqual(entry["status"], "callback_due")
        self.assertEqual(entry["scheduled_card_id"], "C-STATION-SHORT-5")

        status, audit = self.request(
            "GET",
            "/v1/callback/term-audit?" + urlencode({
                "edition_id": scenario.NORTH_EDITION,
                "day": scenario.QUERY_DAY,
                "batch": scenario.OLD_BATCH,
            }),
            VIEW_TOKEN,
        )
        self.assertEqual(status, 200, audit)
        self.assertEqual(
            [row["callback_reader_count"] for row in audit["misapplied_policy_results"]],
            [0, 600, 1200],
        )

        status, appointment = self.request(
            "POST", "/v1/callback/appointments", EDIT_TOKEN,
            scenario.station_appointment(), key="http-station-appt")
        self.assertEqual(status, 200, appointment)
        self.assertTrue(appointment["created"])
        self.assertEqual(appointment["card_id"], "C-STATION-SHORT-5")

        status, appointments = self.request(
            "GET", "/v1/callback/appointments?" + urlencode({
                "edition_id": scenario.STATION_EDITION,
                "day": scenario.QUERY_DAY,
            }), VIEW_TOKEN)
        self.assertEqual(status, 200, appointments)
        self.assertEqual(len(appointments["appointments"]), 1)

    def test_unknown_click_card_returns_404(self):
        status, body = self.request(
            "POST", "/v1/callback/clicks", VIEW_TOKEN,
            {"record_id": "CLK-MISSING", "card_id": "C-DOES-NOT-EXIST"},
            key="missing-card-key")
        self.assertEqual(status, 404)
        self.assertEqual(body["error"], "not_found")

    def test_viewer_cannot_use_existing_edit_route_without_role_change(self):
        # 新 callback 权限已授予 viewer；既有发布权限仍保持隔离。
        status, _ = self.request(
            "POST", "/v1/publish", VIEW_TOKEN,
            {"revision": 1, "expected_generation": 1}, key="should-be-forbidden")
        self.assertEqual(status, 403)
