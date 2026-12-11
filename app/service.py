from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from time import perf_counter

from app import deltas, feedback, inventory, journal, observability, policies, release_checks, releases
from app.access import Actor
from app.callbacks import scenario as callback_scenario
from app.callbacks import store as callback_store
from app.db import Store
from app.domain.contracts import COMMANDS, DEMOS, OTHER_POLICY, POLICY, PROFILE, RECORDS
from app.errors import BusinessError
from app.jsoncodec import integer, object_value
import platform
from app.mutations import operate
from app.search import live_search


class CatalogService:
    def __init__(self, database):
        self.store = Store(database)
        self.store.initialize()

    def seed(self):
        with self.store.transaction(write=True) as db:
            current = releases.active(db)
            if current is not None:
                return {"created": False, **current}
            inventory.ingest(db, [{"id": row["id"], "sequence": 1, "record": row} for row in RECORDS])
            revision = policies.stage(db, POLICY, "seed")["revision"]
            alternate = policies.stage(db, OTHER_POLICY, "seed")["revision"]
            release = releases.publish(db, revision, 0, "seed", "seed")
            journal.append(db, "seed", "seed", release["generation"], {"alternate_revision": alternate})
            return {"created": True, **release}

    def profile(self):
        return {**PROFILE, "operations": COMMANDS, "sample_queries": [item[0] for item in DEMOS]}

    def status(self):
        mode = self.store.check()
        with self.store.transaction() as db:
            release = releases.active(db)
        return {"status": "ok", "python": platform.python_version(), "journal_mode": mode, "generation": release["generation"] if release else 0}

    def info(self, actor):
        actor.require("preview")
        with self.store.transaction() as db:
            return {"current": releases.active(db), "policies": policies.inventory(db),
                    "releases": releases.all_releases(db), "input_high_water": inventory.change_number(db)}

    def search(self, actor, query, observe=False):
        actor.require("search")
        if type(observe) is not bool:
            raise BusinessError("observe must be boolean")
        with self.store.transaction(write=observe) as db:
            result = live_search(db, query, actor)
            if observe:
                result["impression_id"] = feedback.expose(db, actor.name, result["generation"], result)
            return result

    def preview(self, actor, payload):
        actor.require("preview")
        with self.store.transaction() as db:
            return release_checks.preview(db, actor, payload)

    def deltas(self, actor, after=0, ceiling=None, limit=25):
        actor.require("preview")
        with self.store.transaction() as db:
            return deltas.changes_page(db, after, ceiling, limit)

    def events(self, actor, after=0):
        actor.require("audit")
        with self.store.transaction() as db:
            return journal.recent(db, after)

    def measurements(self, actor, generation):
        actor.require("audit")
        with self.store.transaction() as db:
            return observability.measurements(db, generation)

    def add_feedback(self, actor, payload):
        actor.require("feedback")
        with self.store.transaction(write=True) as db:
            return feedback.record(db, actor.name, payload)

    # ------------------------------------------------------------------
    # 试读卡片到期回访
    # ------------------------------------------------------------------

    def callback_query(self, actor, payload):
        actor.require("callback")
        body = object_value(payload, "callback query")
        with self.store.transaction() as db:
            return callback_store.query_summary(db, body)

    def callback_roster(self, actor, payload):
        actor.require("callback")
        body = object_value(payload, "callback roster query")
        with self.store.transaction() as db:
            return callback_store.query_roster(db, body)

    def callback_term_audit(self, actor, payload):
        actor.require("callback")
        body = object_value(payload, "callback term audit")
        with self.store.transaction() as db:
            return callback_store.term_audit(db, body)

    def callback_import_cards(self, actor, payload):
        actor.require("callback")
        body = object_value(payload, "callback cards")
        with self.store.transaction(write=True) as db:
            result = callback_store.import_cards(db, body, actor.name)
            journal.append(db, actor.name, "callback_cards_import", None,
                           {"inserted": result["inserted"], "replayed": result["replayed"]})
            return result

    def callback_record_click(self, actor, payload, key=None):
        actor.require("callback")
        body = object_value(payload, "callback click")
        with self.store.transaction(write=True) as db:
            def apply():
                result = callback_store.record_click(db, body, actor.name)
                journal.append(db, actor.name, "callback_click", None,
                               {"record_id": result["record_id"], "card_id": result["card_id"],
                                "recorded": result["recorded"]})
                return result

            if key:
                return journal.once(db, actor.name, key, "callback_click", body, apply)
            return apply()

    def callback_schedule(self, actor, payload, key=None):
        actor.require("callback")
        body = object_value(payload, "callback appointment")
        with self.store.transaction(write=True) as db:
            def apply():
                result = callback_store.schedule_appointment(db, body, actor.name)
                journal.append(db, actor.name, "callback_appointment", None,
                               {"appointment_id": result["appointment_id"],
                                "reader_id": result["reader_id"], "day": result["day"],
                                "card_id": result["card_id"], "created": result["created"]})
                return result

            if key:
                return journal.once(db, actor.name, key, "callback_appointment", body, apply)
            return apply()

    def callback_appointments(self, actor, edition_id, day=None):
        actor.require("callback")
        with self.store.transaction() as db:
            return callback_store.list_appointments(db, edition_id, day)

    def callback_seed(self, actor):
        actor.require("callback")
        with self.store.transaction(write=True) as db:
            return callback_store.seed_story(db)

    def callback_benchmark(self, actor, query, rounds=25, workers=4):
        """四名领班并发查询的小基准；返回每次服务调用延迟的 P95（毫秒）。"""
        actor.require("callback")
        rounds = integer(rounds, "rounds", 1, 500)
        workers = integer(workers, "workers", 1, 16)
        latencies: list[float] = []
        barrier = Barrier(workers)

        def worker():
            barrier.wait(timeout=10)
            for _ in range(rounds):
                started = perf_counter()
                self.callback_query(actor, query)
                latencies.append((perf_counter() - started) * 1000.0)

        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(lambda _: worker(), range(workers)))

        latencies.sort()
        sample_count = len(latencies)
        # P95 取排序后第 ceil(0.95n) 个样本（0-based 下标再减一）。
        p95_index = min(sample_count - 1, (sample_count * 95 + 99) // 100 - 1)
        return {
            "workers": workers,
            "rounds_per_worker": rounds,
            "samples": sample_count,
            "p95_ms": round(latencies[p95_index], 3),
            "max_ms": round(latencies[-1], 3),
            "threshold_ms": 90,
            "pass": latencies[p95_index] < 90,
        }

    def callback_demo(self, actor):
        """加载题面场景并执行全部关键口径检查，返回结构化验收报告。"""
        actor.require("callback")
        with self.store.transaction(write=True) as db:
            seed_report = callback_store.seed_story(db)

        north_query = callback_scenario.north_query()
        baseline = self.callback_query(actor, north_query)
        old_batch = self.callback_query(actor, callback_scenario.old_batch_query())
        term_audit = self.callback_term_audit(actor, callback_scenario.old_batch_query())

        late_first = self.callback_record_click(
            actor, callback_scenario.LATE_NORTH_CLICK, "story-late-click-key")
        late_same_key = self.callback_record_click(
            actor, callback_scenario.LATE_NORTH_CLICK, "story-late-click-key")
        late_retry_other_key = self.callback_record_click(
            actor, callback_scenario.LATE_NORTH_CLICK, "story-late-click-retry-key")
        after_late = self.callback_query(actor, north_query)

        station = self.callback_roster(actor, callback_scenario.station_query())
        station_entry = next(row for row in station["roster"]
                             if row["edition_id"] == callback_scenario.STATION_EDITION
                             and row["reader_id"] == "R-STATION-1")
        appointment = self.callback_schedule(
            actor, callback_scenario.station_appointment(), "story-station-appointment-key")
        appointment_retry = self.callback_schedule(
            actor, callback_scenario.station_appointment(), "story-station-appointment-key")

        benchmark = self.callback_benchmark(actor, north_query, rounds=25, workers=4)

        # 模拟服务重启：新建服务对象会重新打开并初始化同一个 SQLite 文件。
        restarted_service = CatalogService(self.store.path)
        restarted = restarted_service.callback_query(Actor("restarted-foreman", "viewer"), north_query)

        checks = [
            ("old_seven_day_batch_has_zero_callback_at_day_106",
             old_batch["callback_reader_count"] == 0
             and old_batch["trialing_reader_count"] == 1200),
            ("misapplied_terms_reproduce_0_600_1200",
             [row["callback_reader_count"] for row in term_audit["misapplied_policy_results"]] == [0, 600, 1200]),
            ("north_street_before_late_has_20_callback_and_10_clicked",
             baseline["callback_reader_count"] == 20
             and baseline["clicked_callback_reader_count"] == 10
             and baseline["trialing_reader_count"] == 1200),
            ("late_click_ingests_once_and_same_key_replays",
             late_first["recorded"] is True and late_same_key == late_first
             and late_retry_other_key["recorded"] is False),
            ("north_street_after_late_still_20_callback_and_11_clicked",
             after_late["callback_reader_count"] == 20
             and after_late["clicked_callback_reader_count"] == 11),
            ("station_dual_card_reader_uses_one_callback_slot_on_short_card",
             station["callback_reader_count"] == 1
             and station["clicked_callback_reader_count"] == 1
             and station_entry["status"] == "callback_due"
             and station_entry["slot_count"] == 1
             and station_entry["scheduled_card_id"] == "C-STATION-SHORT-5"
             and station_entry["scheduled_due_day"] == 106
             and station_entry["next_card_id"] == "C-STATION-LONG-7"
             and station_entry["next_due_day"] == 107),
            ("station_appointment_is_single_idempotent_quota",
             appointment["created"] is True and appointment_retry == appointment
             and appointment["card_id"] == "C-STATION-SHORT-5"),
            ("four_concurrent_queries_p95_under_90ms", benchmark["pass"]),
            ("restart_keeps_20_callback_and_11_clicked",
             restarted["callback_reader_count"] == 20
             and restarted["clicked_callback_reader_count"] == 11),
        ]
        return {
            "project": "街线短报·试读卡片到期回访",
            "seed": seed_report,
            "day": callback_scenario.QUERY_DAY,
            "north_before_late": {
                "callback_reader_count": baseline["callback_reader_count"],
                "clicked_callback_reader_count": baseline["clicked_callback_reader_count"],
                "trialing_reader_count": baseline["trialing_reader_count"],
            },
            "old_seven_day_batch": {
                "callback_reader_count": old_batch["callback_reader_count"],
                "trialing_reader_count": old_batch["trialing_reader_count"],
            },
            "term_change_wrong_replay": term_audit["misapplied_policy_results"],
            "late_click": {
                "first": late_first,
                "same_key_replay": late_same_key,
                "other_key_record_replay": late_retry_other_key,
            },
            "north_after_late": {
                "callback_reader_count": after_late["callback_reader_count"],
                "clicked_callback_reader_count": after_late["clicked_callback_reader_count"],
                "trialing_reader_count": after_late["trialing_reader_count"],
            },
            "station_reader": station_entry,
            "appointment": appointment,
            "benchmark": benchmark,
            "restarted": {
                "callback_reader_count": restarted["callback_reader_count"],
                "clicked_callback_reader_count": restarted["clicked_callback_reader_count"],
            },
            "checks": [{"name": name, "pass": bool(passed)} for name, passed in checks],
            "passed": sum(1 for _, passed in checks if passed),
            "total_checks": len(checks),
            "all_pass": all(passed for _, passed in checks),
        }

    def edit(self, actor, action, body, key):
        actor.require("publish" if action in {"publish", "rollback"} else
                      "workflow" if action == "operate" else "edit")
        body = object_value(body)
        with self.store.transaction(write=True) as db:
            def apply():
                if action == "ingest":
                    output = inventory.ingest(db, body.get("events"))
                elif action == "stage":
                    output = policies.stage(db, body.get("policy"), actor.name)
                elif action == "publish":
                    output = release_checks.publish(db, actor, body)
                elif action == "rollback":
                    current = releases.require_generation(db, body.get("expected_generation"))
                    if current is None:
                        raise BusinessError("No publication to roll back")
                    output = releases.publish(db, current["revision"], current["generation"], actor.name,
                                              "rollback", integer(body.get("target_generation"), "target_generation", 1))
                elif action == "operate":
                    output = operate(db, actor, body.get("command"), body.get("payload", {}),
                                     body.get("expected_generation"))
                else:
                    raise BusinessError("Unknown change operation")
                current = releases.active(db)
                journal.append(db, actor.name, action, current["generation"] if current else None,
                               {"result": {name: item for name, item in output.items() if name != "response"}})
                return output
            return journal.once(db, actor.name, key, action, body, apply)

    def demo(self):
        self.seed()
        actor = Actor("demo-viewer", "viewer")
        examples = []
        for query, expected in DEMOS:
            result = self.search(actor, query)
            actual = result["items"][0]["id"] if result["items"] else None
            examples.append({"query": query, "expected": expected, "actual": actual,
                             "pass": actual == expected, "generation": result["generation"]})
        return {"project": PROFILE["title"], "examples": examples,
                "passed": sum(example["pass"] for example in examples)}
