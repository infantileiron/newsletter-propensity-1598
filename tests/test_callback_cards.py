import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

from app.access import Actor
from app.callbacks import scenario
from app.callbacks.domain import build_reader_roster, current_term_audit, query_cohort
from app.errors import BusinessError, Conflict
from app.service import CatalogService

ROOT = Path(__file__).resolve().parents[1]
FOREMAN = Actor("north-foreman", "viewer")
EDITOR = Actor("distribution-editor", "editor")
PUBLISHER = Actor("distribution-publisher", "publisher")


class StoryBoundaryTests(unittest.TestCase):
    def test_original_seven_day_cards_do_not_become_due_at_day_106(self):
        cards = scenario.old_seven_day_cards()
        self.assertEqual(len(cards), 1200)
        self.assertEqual(sum(card["issued_day"] == 100 for card in cards), 600)
        self.assertEqual(sum(card["issued_day"] == 101 for card in cards), 600)
        self.assertTrue(all(card["term_days"] == 7 for card in cards))

        result = query_cohort(cards, [], scenario.old_batch_query())
        self.assertEqual(result["reader_count"], 1200)
        self.assertEqual(result["callback_reader_count"], 0)
        self.assertEqual(result["trialing_reader_count"], 1200)
        self.assertEqual(result["due_card_count"], 0)

    def test_changing_current_term_misapplies_and_reproduces_0_600_1200(self):
        cards = scenario.old_seven_day_cards()
        audit = current_term_audit(cards, scenario.QUERY_DAY, (7, 6, 5))
        self.assertEqual(
            [row["callback_reader_count"] for row in audit["misapplied_policy_results"]],
            [0, 600, 1200],
        )
        self.assertEqual(
            [row["due_card_count"] for row in audit["misapplied_policy_results"]],
            [0, 600, 1200],
        )

    def test_twenty_five_day_cards_have_20_callback_and_10_clicks(self):
        cards = scenario.north_five_day_cards()
        clicks = scenario.initial_north_clicks()
        result = query_cohort(cards, clicks, scenario.north_query())
        self.assertEqual(result["callback_reader_count"], 20)
        self.assertEqual(result["trialing_reader_count"], 0)
        self.assertEqual(result["clicked_callback_reader_count"], 10)
        self.assertEqual(result["clicked_reader_count"], 10)

    def test_late_click_changes_click_count_but_not_callback_count(self):
        cards = scenario.north_five_day_cards()
        clicks = [*scenario.initial_north_clicks(), scenario.LATE_NORTH_CLICK]
        result = query_cohort(cards, clicks, scenario.north_query())
        self.assertEqual(result["callback_reader_count"], 20)
        self.assertEqual(result["clicked_callback_reader_count"], 11)

        # 同一条记录在输入列表中重复出现，也不能重复加人。
        replay = query_cohort(cards, [*clicks, scenario.LATE_NORTH_CLICK], scenario.north_query())
        self.assertEqual(replay["clicked_callback_reader_count"], 11)

    def test_station_reader_with_two_cards_uses_one_short_card_slot(self):
        cards = scenario.station_dual_cards()
        clicks = scenario.station_clicks()
        roster = build_reader_roster(cards, clicks, scenario.QUERY_DAY)
        self.assertEqual(len(roster), 1)
        entry = roster[0]
        self.assertEqual(entry["reader_id"], "R-STATION-1")
        self.assertEqual(entry["status"], "callback_due")
        self.assertEqual(entry["slot_count"], 1)
        self.assertEqual(entry["card_count"], 2)
        self.assertEqual(entry["due_card_ids"], ["C-STATION-SHORT-5"])
        self.assertEqual(entry["pending_card_ids"], ["C-STATION-LONG-7"])
        self.assertEqual(entry["scheduled_card_id"], "C-STATION-SHORT-5")
        self.assertEqual(entry["scheduled_due_day"], 106)
        self.assertEqual(entry["next_card_id"], "C-STATION-LONG-7")
        self.assertEqual(entry["next_due_day"], 107)
        self.assertTrue(entry["clicked"])
        self.assertEqual(entry["click_record_count"], 2)

        summary = query_cohort(cards, clicks, scenario.station_query(include_roster=False))
        self.assertEqual(summary["callback_reader_count"], 1)
        self.assertEqual(summary["clicked_callback_reader_count"], 1)
        self.assertIsNone(summary["roster"])

    def test_rejects_boolean_day_and_bad_term(self):
        with self.assertRaises(ValueError):
            query_cohort([], [], {"edition_id": "ED-A", "day": True})
        with self.assertRaises(ValueError):
            query_cohort([], [], {"edition_id": "ED-A", "day": 106, "include_roster": "yes"})
        with self.assertRaises(ValueError):
            scenario.card("C-1", "R-1", "ED-A", "loc", 100, 0, "batch")


class CallbackStoreStoryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="callback-tests-")
        self.addCleanup(self.temporary.cleanup)
        self.database = Path(self.temporary.name) / "callback.sqlite3"
        self.service = CatalogService(self.database)
        self.seed = self.service.callback_seed(EDITOR)

    def test_seed_contains_exact_story_scale(self):
        self.assertEqual(self.seed["cards_total"], 1222)
        self.assertEqual(self.seed["initial_click_records"], 12)
        self.assertEqual(self.seed["cards_inserted"], 1222)
        self.assertEqual(self.seed["clicks_inserted"], 12)

    def test_full_story_counts_late_idempotency_and_restart(self):
        baseline = self.service.callback_query(FOREMAN, scenario.north_query())
        self.assertEqual(baseline["card_count"], 1220)
        self.assertEqual(baseline["reader_count"], 1220)
        self.assertEqual(baseline["callback_reader_count"], 20)
        self.assertEqual(baseline["trialing_reader_count"], 1200)
        self.assertEqual(baseline["clicked_callback_reader_count"], 10)

        old_batch = self.service.callback_query(FOREMAN, scenario.old_batch_query())
        self.assertEqual(old_batch["callback_reader_count"], 0)
        self.assertEqual(old_batch["trialing_reader_count"], 1200)

        audit = self.service.callback_term_audit(FOREMAN, scenario.old_batch_query())
        self.assertEqual(
            [row["callback_reader_count"] for row in audit["misapplied_policy_results"]],
            [0, 600, 1200],
        )

        first_late = self.service.callback_record_click(
            EDITOR, scenario.LATE_NORTH_CLICK, "late-record-key")
        self.assertTrue(first_late["recorded"])
        same_key_replay = self.service.callback_record_click(
            EDITOR, scenario.LATE_NORTH_CLICK, "late-record-key")
        self.assertEqual(same_key_replay, first_late)
        other_key_replay = self.service.callback_record_click(
            EDITOR, scenario.LATE_NORTH_CLICK, "another-retry-key")
        self.assertFalse(other_key_replay["recorded"])

        after_late = self.service.callback_query(FOREMAN, scenario.north_query())
        self.assertEqual(after_late["callback_reader_count"], 20)
        self.assertEqual(after_late["clicked_callback_reader_count"], 11)

        with self.service.store.transaction() as db:
            late_rows = db.execute(
                "SELECT COUNT(*) FROM callback_click_records WHERE record_id=?",
                (scenario.LATE_NORTH_CLICK["record_id"],),
            ).fetchone()[0]
            north_click_rows = db.execute(
                "SELECT COUNT(*) FROM callback_click_records WHERE edition_id='ED-A'"
            ).fetchone()[0]
        self.assertEqual(late_rows, 1)
        self.assertEqual(north_click_rows, 11)

        # 服务重启后只靠 SQLite 持久状态重算，人数仍为 20/11，北站排班口径也不变。
        restarted = CatalogService(self.database)
        restarted_foreman = Actor("restarted-foreman", "viewer")
        restarted_result = restarted.callback_query(restarted_foreman, scenario.north_query())
        self.assertEqual(restarted_result["callback_reader_count"], 20)
        self.assertEqual(restarted_result["clicked_callback_reader_count"], 11)
        restarted_roster = restarted.callback_roster(restarted_foreman, scenario.station_query())
        restarted_entry = restarted_roster["roster"][0]
        self.assertEqual(restarted_roster["callback_reader_count"], 1)
        self.assertEqual(restarted_entry["status"], "callback_due")
        self.assertEqual(restarted_entry["scheduled_card_id"], "C-STATION-SHORT-5")
        self.assertEqual(restarted_entry["next_due_day"], 107)

    def test_station_roster_and_one_idempotent_appointment(self):
        roster = self.service.callback_roster(FOREMAN, scenario.station_query())
        self.assertEqual(roster["callback_reader_count"], 1)
        entry = roster["roster"][0]
        self.assertEqual(entry["scheduled_card_id"], "C-STATION-SHORT-5")
        self.assertEqual(entry["next_due_day"], 107)

        appointment = self.service.callback_schedule(
            EDITOR, scenario.station_appointment(), "station-appt-key")
        self.assertTrue(appointment["created"])
        self.assertEqual(appointment["card_id"], "C-STATION-SHORT-5")
        replay = self.service.callback_schedule(
            EDITOR, scenario.station_appointment(), "station-appt-key")
        self.assertEqual(replay, appointment)

        # 换一个幂等键重试同一业务名额，唯一约束仍只允许一个预约。
        direct_replay = self.service.callback_schedule(
            EDITOR, scenario.station_appointment(), None)
        self.assertFalse(direct_replay["created"])
        self.assertEqual(direct_replay["appointment_id"], appointment["appointment_id"])

        appointments = self.service.callback_appointments(FOREMAN, scenario.STATION_EDITION, 106)
        self.assertEqual(len(appointments["appointments"]), 1)

        # 不能用第 107 日才到期的长卡占用第 106 日回访名额。
        with self.assertRaises(BusinessError):
            self.service.callback_schedule(
                EDITOR, scenario.station_appointment("C-STATION-LONG-7"), "long-card-key")

    def test_still_trialing_reader_cannot_be_scheduled_as_callback(self):
        card = scenario.card(
            "C-TRIAL-ONLY", "R-TRIAL-ONLY", "ED-TRIAL", "test-location",
            100, 7, "trial-only")
        self.service.callback_import_cards(EDITOR, {"cards": [card]})
        with self.assertRaisesRegex(BusinessError, "试读名额"):
            self.service.callback_schedule(
                EDITOR,
                {"edition_id": "ED-TRIAL", "reader_id": "R-TRIAL-ONLY", "day": 106},
                "trial-appt-key")

    def test_card_replay_is_idempotent_but_changed_print_terms_conflict(self):
        card = scenario.card("C-REPLAY", "R-REPLAY", "ED-A", "north-street", 101, 5, "batch")
        first = self.service.callback_import_cards(EDITOR, {"cards": [card]})
        second = self.service.callback_import_cards(EDITOR, {"cards": [card]})
        self.assertEqual(first["inserted"], 1)
        self.assertEqual(second["replayed"], 1)

        changed = dict(card, term_days=6)
        with self.assertRaises(Conflict):
            self.service.callback_import_cards(EDITOR, {"cards": [changed]})


class CallbackConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="callback-concurrency-")
        self.addCleanup(self.temporary.cleanup)
        self.database = Path(self.temporary.name) / "callback.sqlite3"
        self.service = CatalogService(self.database)
        self.service.callback_seed(PUBLISHER)
        self.foreman = Actor("concurrent-foreman", "viewer")

    def test_four_concurrent_queries_p95_under_90ms(self):
        query = scenario.north_query()
        self.service.callback_query(self.foreman, query)  # warm connection/cache paths
        latencies = []
        barrier = Barrier(4)

        def read_many(_worker):
            barrier.wait(timeout=10)
            for _ in range(25):
                started = time.perf_counter()
                result = self.service.callback_query(self.foreman, query)
                latencies.append((time.perf_counter() - started) * 1000.0)
                self.assertEqual(result["callback_reader_count"], 20)

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(read_many, range(4)))

        self.assertEqual(len(latencies), 100)
        latencies.sort()
        p95_index = (len(latencies) * 95 + 99) // 100 - 1
        p95_ms = latencies[p95_index]
        self.assertLess(p95_ms, 90.0, f"P95 query latency {p95_ms:.2f}ms exceeds 90ms")

    def test_reads_keep_count_during_click_ingestion(self):
        query = scenario.north_query()
        stop_barrier = Barrier(5)
        errors = []

        def write_clicks(_worker):
            stop_barrier.wait(timeout=10)
            try:
                for index in range(1, 201):
                    click = {
                        "record_id": f"CLK-CONC-{index:04d}",
                        "card_id": f"C-OLD-7-D100-{index:04d}",
                        "click_day": 102,
                    }
                    self.service.callback_record_click(
                        PUBLISHER, click, f"conc-write-key-{index}")
            except Exception as error:  # pragma: no cover - reported through future
                errors.append(error)

        def read_queries(_worker):
            stop_barrier.wait(timeout=10)
            for _ in range(60):
                result = self.service.callback_query(self.foreman, query)
                # 点读入账不改变到期口径；北街可回访始终是那 20 张五天卡读者。
                self.assertEqual(result["callback_reader_count"], 20)

        with ThreadPoolExecutor(max_workers=5) as pool:
            writer = pool.submit(write_clicks, 0)
            readers = [pool.submit(read_queries, i) for i in range(4)]
            writer.result(timeout=30)
            for reader in readers:
                reader.result(timeout=30)
        self.assertEqual(errors, [])

    def test_concurrent_same_record_id_lands_once(self):
        payload = scenario.LATE_NORTH_CLICK
        barrier = Barrier(4)
        outcomes = []

        def post(_worker):
            barrier.wait(timeout=10)
            # 故意使用不同幂等键：底层 record_id 主键仍必须保证只加一次人。
            return self.service.callback_record_click(
                PUBLISHER, payload, f"race-key-{_worker}")

        with ThreadPoolExecutor(max_workers=4) as pool:
            outcomes = list(pool.map(post, range(4)))

        self.assertEqual(sum(1 for item in outcomes if item["recorded"]), 1)
        with self.service.store.transaction() as db:
            count = db.execute(
                "SELECT COUNT(*) FROM callback_click_records WHERE record_id=?",
                (payload["record_id"],),
            ).fetchone()[0]
        self.assertEqual(count, 1)
        result = self.service.callback_query(self.foreman, scenario.north_query())
        self.assertEqual(result["clicked_callback_reader_count"], 11)


class CallbackMigrationTests(unittest.TestCase):
    def test_v1_database_gains_callback_tables(self):
        temporary = tempfile.TemporaryDirectory(prefix="callback-migration-")
        self.addCleanup(temporary.cleanup)
        path = Path(temporary.name) / "old.sqlite3"
        db = sqlite3.connect(path)
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE documents (id TEXT PRIMARY KEY, sequence INTEGER, body TEXT, withdrawn INTEGER)")
        db.execute("PRAGMA user_version=1")
        db.commit()
        db.close()

        service = CatalogService(path)
        with service.store.transaction() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 2)
            tables = {row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertIn("callback_cards", tables)
        self.assertIn("callback_click_records", tables)
        service.callback_seed(EDITOR)
        result = service.callback_query(FOREMAN, scenario.north_query())
        self.assertEqual(result["callback_reader_count"], 20)
        self.assertEqual(result["clicked_callback_reader_count"], 10)


class CallbackCliTests(unittest.TestCase):
    def run_cli(self, database, *args, input_json=None):
        env = {**os.environ, "PYTHONPATH": str(ROOT)}
        return subprocess.run(
            [sys.executable, "-m", "app", "--db", str(database),
             "--actor", "cli-foreman", "--role", "viewer", *args],
            input=json.dumps(input_json) if input_json is not None else None,
            capture_output=True, text=True, timeout=20, cwd=ROOT, env=env,
        )

    def test_cli_demo_passes_and_stdin_query_reflects_late_record(self):
        with tempfile.TemporaryDirectory(prefix="callback-cli-") as directory:
            database = Path(directory) / "cli.sqlite3"
            demo = self.run_cli(database, "callback-demo")
            self.assertEqual(demo.returncode, 0, demo.stderr)
            report = json.loads(demo.stdout)
            self.assertTrue(report["all_pass"], report["checks"])

            query = self.run_cli(database, "callback-query", "-", input_json=scenario.north_query())
            self.assertEqual(query.returncode, 0, query.stderr)
            result = json.loads(query.stdout)
            self.assertEqual(result["callback_reader_count"], 20)
            self.assertEqual(result["clicked_callback_reader_count"], 11)


if __name__ == "__main__":
    unittest.main()
