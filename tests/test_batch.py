"""Contract tests for joint multi-event recommendation and reservation rearrangement."""
from concurrent.futures import ThreadPoolExecutor
import json
import subprocess
import sys
import threading
from pathlib import Path

from service.errors import ServiceError

from .domain_support import DatabaseCase

T = 1_800_000_000
DAY = 86_400
REPO_ROOT = Path(__file__).resolve().parent.parent


def kit_data(item_id, tools, deposit=80, capacity=2, revision=1, status="available",
             substitutes=None, checkout_minutes=0, market="station", groups=("crew",),
             available=None):
    return {
        "item_id": item_id, "market": market, "revision": revision,
        "capacity": capacity, "status": status,
        "spec": {
            "tools": tools, "groups": list(groups),
            "substitutes": substitutes or {},
            "available": list(available or (T - 100_000, T + 200_000)),
            "deposit": deposit, "checkout_minutes": checkout_minutes,
        },
    }


def request_data(request_id, required, audience="ops", market="station", revision=1,
                 max_deposit=100, substitution_limit=2, units=1, group="crew",
                 use_interval=(T + 3_600, T + 7_200),
                 valid_from=T - DAY, valid_until=T + 30 * DAY, status="open"):
    return {
        "audience": audience, "market": market, "request_id": request_id,
        "revision": revision, "valid_from": valid_from, "valid_until": valid_until,
        "units": units, "status": status,
        "criteria": {
            "required": required, "use_interval": list(use_interval),
            "group": group, "max_deposit": max_deposit,
            "substitution_limit": substitution_limit,
        },
    }


class BatchCase(DatabaseCase):
    def publish_kit(self, *args, **kwargs):
        return self.call("publish-kit", kit_data(*args, **kwargs))

    def publish_request(self, *args, **kwargs):
        return self.call("publish-event-needs", request_data(*args, **kwargs))

    def hold_on(self, request_id, decision_id, item_id, commitment_id, at=T,
                audience="ops"):
        self.call("recommend-kit", {"audience": audience, "decision_id": decision_id,
                                    "request_id": request_id, "as_of": at})
        return self.call("hold-checkout", {
            "audience": audience, "decision_id": decision_id, "item_id": item_id,
            "commitment_id": commitment_id, "as_of": at})

    def batch(self, ids, batch_id="plan-1", at=T, audience="ops", extra=None):
        data = {"audience": audience, "batch_id": batch_id, "request_ids": ids, "as_of": at}
        if extra:
            data.update(extra)
        return self.call("recommend-batch", data)

    @staticmethod
    def by_request(plan):
        return {a["request_id"]: a for a in plan["assignments"]}

    def counted_load(self, now=T + 10_000):
        with self.app.storage.connection() as db:
            rows = db.execute("""
                SELECT k.item_id, k.capacity,
                       coalesce((SELECT sum(units) FROM checkout_ledger b
                                 WHERE b.item_id=k.item_id AND (
                                     b.state='committed' OR
                                     (b.state='held' AND b.expires_at>?
                                      AND b.item_revision=k.revision))),0) AS used
                FROM kit_inventory_revisions k
                WHERE k.revision=(SELECT max(v.revision) FROM kit_inventory_revisions v
                                  WHERE v.item_id=k.item_id)
            """, (now,)).fetchall()
            return {row["item_id"]: (row["used"], row["capacity"]) for row in rows}

    def build_station(self):
        self.publish_kit("k-drill-a", {"drill": 2}, deposit=80, capacity=2)
        self.publish_kit("k-drill-b", {"drill": 1}, deposit=30, capacity=1)
        self.publish_kit("k-saw", {"saw": 2}, deposit=50, capacity=2)
        self.publish_request("evt-alpha", {"drill": 1})
        self.publish_request("evt-beta", {"drill": 1})
        self.publish_request("evt-gamma", {"saw": 1})
        self.hold_on("evt-alpha", "dec-alpha", "k-drill-a", "h1")
        return self.batch(["evt-alpha", "evt-beta", "evt-gamma"])

    def hold_batch_payload(self):
        mapping = {"evt-alpha": "h1", "evt-beta": "h2", "evt-gamma": "h3"}
        return {"audience": "ops", "batch_id": "plan-1", "as_of": T,
                "reservations": [{"request_id": rid, "commitment_id": cid}
                                 for rid, cid in mapping.items()]}


class BatchPlanningTests(BatchCase):
    def setUp(self):
        super().setUp()
        self.build_station()

    def test_joint_plan_maximizes_equipped_then_minimizes_changes_then_score(self):
        plan = self.batch(["evt-alpha", "evt-beta", "evt-gamma"])
        self.assertEqual(plan["summary"]["events"], 3)
        self.assertEqual(plan["summary"]["equipped"], 3)
        self.assertEqual(plan["summary"]["unequipped"], 0)
        self.assertEqual(plan["summary"]["changes"], 0)
        self.assertEqual(plan["summary"]["held"], 1)
        self.assertEqual(plan["summary"]["unbooked"], 2)
        self.assertEqual(plan["summary"]["total_score"], 209)
        assigned = self.by_request(plan)
        # Keeping the existing h1 on k-drill-a beats the equally-scored switch.
        self.assertEqual(assigned["evt-alpha"]["item_id"], "k-drill-a")
        self.assertFalse(assigned["evt-alpha"]["changed"])
        self.assertEqual(assigned["evt-alpha"]["commitment_id"], "h1")
        self.assertEqual(assigned["evt-beta"]["item_id"], "k-drill-b")
        self.assertEqual(assigned["evt-gamma"]["item_id"], "k-saw")
        self.assertEqual(plan["item_ids"],
                         ["k-drill-a", "k-drill-b", "k-saw"])
        # The stored original recommendation is readable unchanged.
        stored = self.call("batch-recommendation",
                           {"audience": "ops", "batch_id": "plan-1"})
        self.assertEqual(stored["summary"], plan["summary"])
        self.assertEqual([a["item_id"] for a in stored["assignments"]],
                         plan["item_ids"])

    def test_batch_identifier_is_durable_and_cannot_be_reused_for_other_input(self):
        self.batch(["evt-alpha"], batch_id="plan-dup")
        again = self.batch(["evt-alpha"], batch_id="plan-dup")
        self.assertEqual(again["batch_id"], "plan-dup")
        self.rejected("recommend-batch",
                      {"audience": "ops", "batch_id": "plan-dup",
                       "request_ids": ["evt-beta"], "as_of": T},
                      "batch_conflict", 409)
        self.rejected("batch-recommendation",
                      {"audience": "outsider", "batch_id": "plan-dup"},
                      "unknown_batch", 404)

    def test_batch_input_validation(self):
        self.rejected("recommend-batch",
                      {"audience": "ops", "batch_id": "bad-id",
                       "request_ids": [], "as_of": T},
                      "invalid_action_input", 422)
        self.rejected("recommend-batch",
                      {"audience": "ops", "batch_id": "bad-id",
                       "request_ids": ["evt-alpha", "evt-alpha"], "as_of": T},
                      "invalid_action_input", 422)
        self.call("publish-event-needs",
                  request_data("evt-other-market", {"drill": 1}, market="other-station"))
        self.rejected("recommend-batch",
                      {"audience": "ops", "batch_id": "plan-mixed",
                       "request_ids": ["evt-alpha", "evt-other-market"], "as_of": T},
                      "invalid_action_input", 422)
        self.call("publish-event-needs",
                  request_data("evt-alpha", {"drill": 1}, revision=2, status="paused"))
        self.rejected("recommend-batch",
                      {"audience": "ops", "batch_id": "plan-paused",
                       "request_ids": ["evt-alpha"], "as_of": T},
                      "request_inactive", 409)

    def test_recommend_kit_accepts_request_ids_as_batch_entry(self):
        result = self.call("recommend-kit",
                           {"audience": "ops", "decision_id": "plan-via-kit",
                            "request_ids": ["evt-gamma"], "as_of": T})
        self.assertEqual(result["batch_id"], "plan-via-kit")
        self.assertEqual(result["assignments"][0]["item_id"], "k-saw")

    def test_alias_action_names_reach_same_planner(self):
        via_alias = self.call("batch-recommend",
                              {"audience": "ops", "batch_id": "plan-alias",
                               "request_ids": ["evt-gamma"], "as_of": T})
        self.assertEqual(via_alias["assignments"][0]["item_id"], "k-saw")
        read_alias = self.call("joint-recommendation",
                               {"audience": "ops", "batch_id": "plan-alias"})
        self.assertEqual(read_alias["batch_id"], "plan-alias")


class BatchObjectiveScenarios(BatchCase):
    """Isolated stations for each lexicographic tie-break rule."""

    def test_more_equipped_takes_priority_over_fewer_changes(self):
        # k-anchor is the only saw source and is held by evt-a; evt-a can move
        # to k-drill so both events become equipped (one switch).
        self.publish_kit("k-anchor", {"drill": 1, "saw": 1}, deposit=80, capacity=1)
        self.publish_kit("k-drill", {"drill": 1}, deposit=70, capacity=1)
        self.publish_request("evt-a", {"drill": 1})
        self.publish_request("evt-b", {"saw": 1})
        self.hold_on("evt-a", "dec-a", "k-anchor", "ha")
        plan = self.batch(["evt-a", "evt-b"], batch_id="plan-tight")
        self.assertEqual(plan["summary"]["equipped"], 2)
        self.assertEqual(plan["summary"]["changes"], 1)
        assigned = self.by_request(plan)
        self.assertEqual(assigned["evt-a"]["item_id"], "k-drill")
        self.assertTrue(assigned["evt-a"]["changed"])
        self.assertEqual(assigned["evt-a"]["baseline"]["item_id"], "k-anchor")
        self.assertEqual(assigned["evt-b"]["item_id"], "k-anchor")

    def test_equal_equipped_and_changes_prefers_total_score_then_identity(self):
        self.publish_kit("k-high", {"drill": 1}, deposit=0, capacity=1)
        self.publish_kit("k-low", {"drill": 1}, deposit=90, capacity=2)
        self.publish_request("evt-1", {"drill": 1})
        self.publish_request("evt-2", {"drill": 1})
        plan = self.batch(["evt-1", "evt-2"], batch_id="plan-score")
        self.assertEqual(plan["summary"]["equipped"], 2)
        self.assertEqual(plan["summary"]["changes"], 0)
        self.assertEqual(plan["summary"]["total_score"], 141)
        assigned = self.by_request(plan)
        self.assertEqual(assigned["evt-1"]["item_id"], "k-high")
        self.assertEqual(assigned["evt-2"]["item_id"], "k-low")

    def test_switch_choices_cannot_raise_deposit_or_substitutions(self):
        self.publish_kit("k-orig", {"drill": 2}, deposit=80, capacity=2,
                         substitutes={"clamp": ["drill"]})
        self.publish_kit("k-deposit-up", {"drill": 2}, deposit=95, capacity=2,
                         substitutes={"clamp": ["drill"]})
        self.publish_kit("k-subs-up", {"driver": 2}, deposit=70, capacity=2,
                         substitutes={"clamp": ["driver"], "drill": ["driver"]})
        self.publish_request("evt-term", {"clamp": 1, "drill": 1},
                            substitution_limit=2)
        self.hold_on("evt-term", "dec-term", "k-orig", "ht")
        plan = self.batch(["evt-term"], batch_id="plan-terms")
        self.assertEqual(plan["summary"]["equipped"], 1)
        self.assertEqual(plan["summary"]["changes"], 0)
        assigned = self.by_request(plan)
        self.assertEqual(assigned["evt-term"]["item_id"], "k-orig")
        self.assertEqual(plan["exclusions"]["evt-term"]["terms_increased"], 2)


class BatchWorkflowTests(BatchCase):
    def test_hold_batch_reserves_all_under_original_numbers(self):
        self.build_station()
        result = self.call("hold-batch", self.hold_batch_payload())
        self.assertEqual(result["counts"],
                         {"created": 2, "updated": 0, "unchanged": 1, "committed": 0})
        self.assertEqual({o["commitment_id"]: o["action"] for o in result["outcomes"]},
                         {"h1": "unchanged", "h2": "created", "h3": "created"})
        h2 = self.call("checkout-ticket", {"audience": "ops", "commitment_id": "h2"})
        self.assertEqual(h2["state"], "held")
        self.assertEqual(h2["item_id"], "k-drill-b")
        self.assertEqual(h2["origin_item_id"], "k-drill-b")
        h1 = self.call("checkout-ticket", {"audience": "ops", "commitment_id": "h1"})
        self.assertEqual(h1["origin_item_id"], "k-drill-a")
        status = self.call("batch-status",
                           {"audience": "ops", "batch_id": "plan-1", "as_of": T + 60})
        self.assertEqual(len(status["commitments"]), 3)
        self.assertEqual(
            {t["commitment_id"]: t["item_id"] for t in status["commitments"]},
            {"h1": "k-drill-a", "h2": "k-drill-b", "h3": "k-saw"})
        original_beta = next(a for a in status["original"]["assignments"]
                             if a["request_id"] == "evt-beta")
        self.assertEqual(original_beta["item_id"], "k-drill-b")
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM checkout_ledger").fetchone()[0], 3)
            self.assertEqual(db.execute("SELECT count(*) FROM checkout_swap_events").fetchone()[0], 0)

    def test_idempotent_batch_hold_retry_does_not_add_rows(self):
        self.build_station()
        key = "batch-hold-retry-key"
        payload = self.hold_batch_payload()
        first, replayed_first = self.app.dispatch("hold-batch", payload, key)
        second, replayed_second = self.app.dispatch("hold-batch", payload, key)
        self.assertFalse(replayed_first)
        self.assertTrue(replayed_second)
        self.assertEqual(first["counts"], second["counts"])
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM checkout_ledger").fetchone()[0], 3)
            self.assertEqual(
                db.execute("SELECT count(*) FROM service_receipt WHERE request_id=?",
                           (key,)).fetchone()[0], 1)

    def test_swap_uses_original_number_and_retry_is_convergent(self):
        self.build_station()
        self.call("hold-batch", self.hold_batch_payload())
        self.publish_kit("k-drill-c", {"drill": 1}, deposit=20, capacity=1)
        swapped = self.call("swap-checkout", {
            "audience": "ops", "commitment_id": "h2", "item_id": "k-drill-c",
            "as_of": T + 100})
        self.assertTrue(swapped["changed"])
        self.assertEqual(swapped["item_id"], "k-drill-c")
        self.assertEqual(swapped["origin_item_id"], "k-drill-b")
        self.assertEqual(swapped["swap_count"], 1)
        retry = self.call("swap-checkout", {
            "audience": "ops", "commitment_id": "h2", "item_id": "k-drill-c",
            "as_of": T + 100})
        self.assertFalse(retry["changed"])
        self.assertEqual(retry["swap_count"], 1)
        _, replayed = self.app.dispatch("swap-checkout", {
            "audience": "ops", "commitment_id": "h2", "item_id": "k-drill-c",
            "as_of": T + 100}, "swap-retry-key")
        self.assertFalse(replayed)
        _, replayed_again = self.app.dispatch("swap-checkout", {
            "audience": "ops", "commitment_id": "h2", "item_id": "k-drill-c",
            "as_of": T + 100}, "swap-retry-key")
        self.assertTrue(replayed_again)
        confirmed = self.call("confirm-checkout", {
            "audience": "ops", "commitment_id": "h2", "as_of": T + 120})
        self.assertEqual(confirmed["state"], "committed")
        self.assertEqual(confirmed["item_id"], "k-drill-c")
        ticket = self.call("checkout-ticket", {"audience": "ops", "commitment_id": "h2"})
        self.assertEqual(ticket["item_id"], "k-drill-c")
        self.assertEqual(ticket["origin_item_id"], "k-drill-b")
        self.assertEqual(ticket["origin_details"]["substitutions"], 0)
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM checkout_ledger").fetchone()[0], 3)
            self.assertEqual(db.execute("SELECT count(*) FROM checkout_swap_events").fetchone()[0], 1)
        loads = self.counted_load(now=T + 200)
        self.assertLessEqual(loads["k-drill-c"][0], loads["k-drill-c"][1])
        self.assertEqual(loads["k-drill-b"][0], 0)

    def test_swap_rejects_committed_and_term_increases(self):
        self.build_station()
        self.call("hold-batch", self.hold_batch_payload())
        self.call("confirm-checkout",
                  {"audience": "ops", "commitment_id": "h1", "as_of": T + 60})
        self.rejected("swap-checkout",
                      {"audience": "ops", "commitment_id": "h1", "item_id": "k-drill-b",
                       "as_of": T + 100},
                      "commitment_committed", 409)
        self.rejected("swap-checkout",
                      {"audience": "ops", "commitment_id": "h2", "item_id": "k-drill-a",
                       "as_of": T + 100},
                      "terms_increased", 409)
        self.rejected("swap-checkout",
                      {"audience": "ops", "commitment_id": "h2", "item_id": "missing-kit",
                       "as_of": T + 100},
                      "unknown_supply", 404)

    def test_rearrange_rehomes_stale_hold_then_confirm_uses_original_id(self):
        self.publish_kit("k-main", {"drill": 1}, deposit=80, capacity=1)
        self.publish_kit("k-alt", {"drill": 1}, deposit=70, capacity=1)
        self.publish_request("evt-one", {"drill": 1})
        self.hold_on("evt-one", "dec-one", "k-main", "h1")
        plan = self.batch(["evt-one"], batch_id="plan-stale")
        self.assertEqual(self.by_request(plan)["evt-one"]["item_id"], "k-main")
        self.call("hold-batch", {"audience": "ops", "batch_id": "plan-stale", "as_of": T,
                                 "reservations": [{"request_id": "evt-one",
                                                    "commitment_id": "h1"}]})
        self.call("set-kit-status", {"item_id": "k-main", "expected_revision": 1,
                                      "status": "suspended"})
        self.rejected("confirm-checkout",
                      {"audience": "ops", "commitment_id": "h1", "as_of": T + 100},
                      "stale_supply", 409)
        rearranged = self.call("rearrange-batch",
                               {"audience": "ops", "batch_id": "plan-stale", "as_of": T + 100})
        self.assertEqual(len(rearranged["changes"]), 1)
        change = rearranged["changes"][0]
        self.assertTrue(change["swapped"])
        self.assertEqual(change["from_item_id"], "k-main")
        self.assertEqual(change["to_item_id"], "k-alt")
        ticket = self.call("checkout-ticket", {"audience": "ops", "commitment_id": "h1"})
        self.assertEqual(ticket["item_id"], "k-alt")
        self.assertEqual(ticket["origin_item_id"], "k-main")
        self.assertEqual(ticket["swap_count"], 1)
        confirmed = self.call("confirm-checkout",
                             {"audience": "ops", "commitment_id": "h1", "as_of": T + 120})
        self.assertEqual(confirmed["state"], "committed")
        self.assertEqual(confirmed["item_id"], "k-alt")
        history = self.call("batch-history",
                            {"audience": "ops", "batch_id": "plan-stale"})
        self.assertEqual(len(history["rearrangements"]), 1)
        self.assertEqual(history["rearrangements"][0]["changes"][0]["to_item_id"], "k-alt")

    def test_concurrent_confirm_and_rearrange_preserve_allocation_invariants(self):
        self.build_station()
        self.call("hold-batch", self.hold_batch_payload())
        barrier = threading.Barrier(5)
        errors = []

        def confirm(cid):
            barrier.wait()
            try:
                return self.call("confirm-checkout",
                                 {"audience": "ops", "commitment_id": cid, "as_of": T + 60})
            except ServiceError as exc:
                errors.append(exc)
                return None

        def rearrange():
            barrier.wait()
            try:
                return self.call("rearrange-batch",
                                 {"audience": "ops", "batch_id": "plan-1", "as_of": T + 60})
            except ServiceError as exc:
                errors.append(exc)
                return None

        with ThreadPoolExecutor(max_workers=6) as pool:
            futures = [pool.submit(confirm, "h1"), pool.submit(confirm, "h2"),
                       pool.submit(rearrange), pool.submit(rearrange),
                       pool.submit(rearrange),
                       pool.submit(lambda: self.call(
                           "batch-recommendation",
                           {"audience": "ops", "batch_id": "plan-1"}))]
            results = [future.result() for future in futures]
        self.assertEqual(errors, [], [f"{e.code}: {e}" for e in errors])
        self.assertTrue(all(result is not None for result in results[:5]))
        h1 = self.call("checkout-ticket", {"audience": "ops", "commitment_id": "h1"})
        h2 = self.call("checkout-ticket", {"audience": "ops", "commitment_id": "h2"})
        h3 = self.call("checkout-ticket", {"audience": "ops", "commitment_id": "h3"})
        self.assertEqual((h1["state"], h1["item_id"]), ("committed", "k-drill-a"))
        self.assertEqual((h2["state"], h2["item_id"]), ("committed", "k-drill-b"))
        self.assertEqual(h3["state"], "held")
        loads = self.counted_load(now=T + 60)
        for item_id, (used, capacity) in loads.items():
            self.assertLessEqual(used, capacity, f"{item_id} over capacity")
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM checkout_ledger").fetchone()[0], 3)

    def test_concurrent_duplicate_confirm_commits_once(self):
        self.build_station()
        self.call("hold-batch", self.hold_batch_payload())
        barrier = threading.Barrier(5)

        def confirm():
            barrier.wait()
            return self.call("confirm-checkout",
                             {"audience": "ops", "commitment_id": "h1", "as_of": T + 60})

        with ThreadPoolExecutor(max_workers=5) as pool:
            results = list(pool.map(lambda _: confirm(), range(5)))
        self.assertTrue(all(result["state"] == "committed" for result in results))
        with self.app.storage.connection() as db:
            states = db.execute(
                "SELECT state, count(*) c FROM checkout_ledger WHERE commitment_id='h1' "
                "GROUP BY state").fetchall()
            self.assertEqual([(row["state"], row["c"]) for row in states],
                             [("committed", 1)])
            self.assertEqual(
                db.execute("SELECT coalesce(sum(units),0) FROM checkout_ledger "
                           "WHERE commitment_id='h1'").fetchone()[0], 1)


class BatchCliTests(BatchCase):
    def test_cli_exposes_and_runs_batch_action(self):
        help_result = subprocess.run(
            [sys.executable, "-m", "service", "--help"],
            check=True, capture_output=True, text=True, cwd=REPO_ROOT)
        self.assertIn("recommend-batch", help_result.stdout)
        db_path = Path(self.directory.name) / "cli-batch.sqlite3"
        self.run_cli(db_path, "publish-kit", kit_data("k-solo", {"drill": 1},
                                                        deposit=10, capacity=1))
        self.run_cli(db_path, "publish-event-needs",
                     request_data("evt-solo", {"drill": 1}))
        completed = self.run_cli(
            db_path, "recommend-batch",
            {"audience": "ops", "batch_id": "cli-plan",
             "request_ids": ["evt-solo"], "as_of": T})
        payload = json.loads(completed.stdout)
        self.assertFalse(payload["replayed"])
        self.assertEqual(payload["result"]["assignments"][0]["item_id"], "k-solo")

    @staticmethod
    def run_cli(db_path, action, body):
        return subprocess.run(
            [sys.executable, "-m", "service", "--db", str(db_path), action,
             "--json", json.dumps(body)],
            check=True, capture_output=True, text=True, cwd=REPO_ROOT)
