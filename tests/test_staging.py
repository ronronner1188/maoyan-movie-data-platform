import ast
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import batch
import staging


NOW = datetime(2026, 12, 6, tzinfo=timezone.utc)
DAY = "2026-11-11"


def source(key="hot", count=1, *, required=True, keys=None):
    result = {"source_key": key, "required": required, "expected_count": count}
    if keys is not None:
        result["expected_item_keys"] = keys
    return result


def snapshot(movie_id=10, **changes):
    return {
        "movie_id": movie_id, "snapshot_date": DAY, "title": "Film",
        "score": 8.5, "duration": 90, "score_count": 12, "want_count": 20,
        "release_date": "2026-10-01", "box_office": 100, "box_first_week": 60,
        "category": "hot", **changes,
    }


def card(board_type="daily_box", rank="3", metric="box_daily", value=100, **changes):
    return {
        "movie_id": 10, "board_type": board_type, "board_name": board_type,
        "board_rank": rank, "board_metric": metric, "board_metric_value": value,
        "fetch_date": DAY, "title": "Film", "director": "", "star": "Actor",
        "score": 8.5, "release_date": "2026-10-01", "duration": 90,
        "film_type": "Drama", "country": "CN", "box_office": 100, "box_first_week": 60,
        **changes,
    }


class StagingTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.conn = sqlite3.connect(self.root / "staging.sqlite3")
        self.addCleanup(self.conn.close)
        staging.initialize_staging_schema(self.conn)

    def create(self, *sources, kind="snapshot", start=True, **metadata):
        specs = list(sources) or [source()]
        item = batch.create_batch(self.conn, kind, snapshot_date=DAY,
                                  source_manifest={"version": 1, "sources": specs})
        batch_id = item["batch_id"]
        if start:
            batch.update_batch_status(self.conn, batch_id, "COLLECTING", **metadata)
        return batch_id

    def register(self, batch_id, key, *, origin="hot", kind="snapshot"):
        return batch.register_batch_item(self.conn, batch_id, origin, kind, key)

    def end(self, batch_id, key, state="SUCCEEDED", *, origin="hot", kind="snapshot", payload=None):
        options = {"payload": payload} if state == "SUCCEEDED" else {"last_error": "request failed"}
        return batch.update_batch_item(self.conn, batch_id, origin, kind, key, state, **options)

    def complete(self, batch_id, row=None, *, origin="hot", kind="snapshot", key=None, evidence=None):
        row = snapshot() if row is None else row
        key = key if key is not None else staging.staged_record_key(kind, row)
        self.register(batch_id, key, origin=origin, kind=kind)
        batch.record_item_attempt(self.conn, batch_id, origin, kind, key)
        return staging.record_candidate_success(self.conn, batch_id, kind, origin, key, row, evidence=evidence)

    def gate(self, batch_id, **options):
        return staging.evaluate_batch_gate(self.conn, batch_id, now=NOW, **options)

    def completeness(self, batch_id):
        return staging.validate_source_completeness(self.conn, batch_id)

    def record_issues(self, report):
        return {reason for r in report["quality"]["results"] if r["rule"] == "staging.candidate_integrity"
                for issue in r["details"] for reason in issue["reasons"]}

    def test_initialize_schema_and_constraints(self):
        self.assertEqual(self.conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        names = {row[0] for row in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertEqual(names, {"collection_batches", "collection_batch_items", "collection_staged_records"})
        indexes = self.conn.execute("PRAGMA index_list(collection_staged_records)").fetchall()
        keys = self.conn.execute("SELECT name FROM pragma_index_info(?) ORDER BY seqno", (indexes[0][1],))
        self.assertEqual([row[0] for row in keys], ["batch_id", "record_kind", "source_key", "record_key"])
        fk = self.conn.execute("PRAGMA foreign_key_list(collection_staged_records)").fetchone()
        self.assertEqual(fk[2:5], ("collection_batches", "batch_id", "batch_id"))

    def test_repeat_initialization_is_safe_and_conflict_rolls_back(self):
        batch_id = self.create()
        inserted = self.complete(batch_id)
        staging.initialize_staging_schema(self.conn)
        self.assertEqual(staging.get_staged_records(self.conn, batch_id), [inserted])
        conflict = sqlite3.connect(self.root / "conflict.sqlite3")
        self.addCleanup(conflict.close)
        conflict.execute("CREATE TABLE collection_staged_records (legacy INTEGER)")
        with self.assertRaisesRegex(sqlite3.OperationalError, "Conflicting staging"):
            staging.initialize_staging_schema(conflict)
        objects = conflict.execute("SELECT name FROM sqlite_master ORDER BY name").fetchall()
        self.assertEqual(objects, [("collection_staged_records",)])

    def test_stage_complete_candidate_and_evidence(self):
        batch_id = self.create()
        row = snapshot()
        result = self.complete(batch_id, row, evidence={"page": 1})
        self.assertEqual(result["payload"], row)
        self.assertEqual(result["evidence"], {"page": 1})
        self.assertEqual(len(result["content_hash"]), 64)
        self.assertEqual(staging.get_staged_records(self.conn, batch_id), [result])

    def test_same_record_is_idempotent(self):
        batch_id = self.create()
        old = self.complete(batch_id, evidence={"page": 1})
        again = staging.stage_record(self.conn, batch_id, "snapshot", "hot", dict(reversed(list(snapshot().items()))),
                                     evidence={"page": 1})
        self.assertEqual(again, old)
        self.assertEqual(len(staging.get_staged_records(self.conn, batch_id)), 1)
        with self.assertRaisesRegex(ValueError, "different source task"):
            staging.stage_record(self.conn, batch_id, "snapshot", "hot", snapshot(), item_key="other")

    def test_batch_records_are_isolated(self):
        left, right = self.create(), self.create()
        self.complete(left, snapshot(title="Left"))
        self.complete(right, snapshot(title="Right"))
        self.assertEqual(staging.get_staged_records(self.conn, left)[0]["payload"]["title"], "Left")
        self.assertEqual(staging.get_staged_records(self.conn, right)[0]["payload"]["title"], "Right")

    def test_different_boards_keep_rank_metric_and_keys(self):
        batch_id = self.create(source("all-boards", 2), kind="board")
        first, second = card(), card("want_all", "8", "want", 200)
        for row in (first, second):
            self.complete(batch_id, row, origin="all-boards", kind="board", evidence={"card": row})
        records = staging.get_staged_records(self.conn, batch_id)
        self.assertEqual(len({r["record_key"] for r in records}), 2)
        self.assertEqual({(r["payload"]["board_type"], r["payload"]["board_rank"],
                           r["payload"]["board_metric_value"]) for r in records},
                         {("daily_box", "3", 100), ("want_all", "8", 200)})

    def test_validating_and_passed_cannot_change_staging(self):
        batch_id = self.create()
        old = self.complete(batch_id)
        batch.update_batch_status(self.conn, batch_id, "VALIDATING")
        with self.assertRaises(ValueError):
            staging.stage_record(self.conn, batch_id, "snapshot", "hot", snapshot())
        self.assertTrue(self.gate(batch_id)["passed"])
        with self.assertRaises(ValueError):
            staging.stage_record(self.conn, batch_id, "snapshot", "hot", snapshot(title="Late"))
        self.assertEqual(staging.get_staged_records(self.conn, batch_id), [old])

    def test_published_batch_cannot_stage_any_candidate(self):
        batch_id = self.create()
        self.complete(batch_id)
        self.gate(batch_id)
        batch.update_batch_status(self.conn, batch_id, "PUBLISHED")
        with self.assertRaisesRegex(ValueError, "PUBLISHED"):
            staging.stage_record(self.conn, batch_id, "snapshot", "hot", snapshot(11))

    def test_all_required_sources_complete_using_keys_or_valid_evidence(self):
        batch_id = self.create(source("hot", keys=["one"]), source("coming", None))
        batch.record_source_manifest(self.conn, batch_id, {"version": 1, "sources": [
            source("hot", keys=["one"]),
            {**source("coming", None), "completion_evidence": {
                "kind": "pagination_end", "source_ref": "fixture:coming/page2",
                "terminal_marker": "has_more=false", "item_keys": ["two"],
            }},
        ]}, expected_count=2)
        self.complete(batch_id, key="one")
        self.complete(batch_id, snapshot(11), origin="coming", key="two")
        result = self.completeness(batch_id)
        self.assertEqual(result["status"], "COMPLETE")
        self.assertEqual(result["required_totals"]["expected_count"], 2)
        self.assertTrue(self.gate(batch_id)["passed"])
        zero = self.create({**source(count=0), "completion_evidence": {
            "kind": "source_end", "source_ref": "fixture:empty", "terminal_marker": "end", "item_keys": [],
        }})
        self.assertTrue(self.gate(zero)["passed"])

    def test_required_source_is_missing(self):
        batch_id = self.create(source(), source("coming"))
        self.complete(batch_id)
        result = self.gate(batch_id)
        absent = result["completeness"]["required_sources"][1]
        self.assertIn("source_missing", absent["issues"])
        self.assertFalse(result["passed"])
        zero = self.create(source(count=0))
        self.assertEqual(self.gate(zero)["status"], "REJECTED")

    def test_expected_candidate_count_too_small(self):
        batch_id = self.create(source(count=2))
        self.complete(batch_id)
        self.assertIn("expected_count_mismatch", self.completeness(batch_id)["required_sources"][0]["issues"])

    def test_missing_expected_task_even_when_counts_match(self):
        batch_id = self.create(source(keys=["wanted"]))
        self.complete(batch_id, key="wrong")
        source_result = self.completeness(batch_id)["required_sources"][0]
        self.assertEqual(source_result["missing_tasks"], ["wanted"])
        self.assertEqual(source_result["extra_tasks"], ["wrong"])
        self.assertFalse(self.gate(batch_id)["passed"])

    def test_failed_task_cannot_pass(self):
        batch_id = self.create()
        self.register(batch_id, "failed")
        batch.record_item_attempt(self.conn, batch_id, "hot", "snapshot", "failed")
        self.end(batch_id, "failed", "FAILED")
        result = self.gate(batch_id)
        self.assertEqual(result["status"], "REJECTED")
        self.assertEqual(result["completeness"]["required_sources"][0]["failed_tasks"], ["failed"])

    def test_running_task_cannot_pass_and_is_reported(self):
        batch_id = self.create()
        self.register(batch_id, "running")
        batch.record_item_attempt(self.conn, batch_id, "hot", "snapshot", "running")
        with self.assertRaises(ValueError):
            batch.update_batch_status(self.conn, batch_id, "VALIDATING")
        result = self.gate(batch_id)
        self.assertEqual(result["status"], "REJECTED")
        self.assertEqual(result["completeness"]["unfinished_tasks"][0]["item_key"], "running")

    def test_unknown_source_scope_is_unverifiable(self):
        batch_id = self.create({**source(count=None), "completion_evidence": {"completed": True}})
        self.complete(batch_id)
        result = self.gate(batch_id)
        self.assertEqual(result["completeness"]["required_sources"][0]["status"], "UNVERIFIABLE")
        self.assertEqual(result["status"], "REJECTED")

    def test_optional_terminal_failure_stays_out_of_required_totals(self):
        batch_id = self.create(source(), source("bonus", required=False))
        self.complete(batch_id)
        self.register(batch_id, "bonus-task", origin="bonus")
        batch.record_item_attempt(self.conn, batch_id, "bonus", "snapshot", "bonus-task")
        self.end(batch_id, "bonus-task", "FAILED", origin="bonus")
        result = self.gate(batch_id)
        self.assertTrue(result["passed"])
        self.assertEqual(result["completeness"]["required_totals"]["success_count"], 1)
        self.assertEqual(result["completeness"]["optional_sources"][0]["status"], "INCOMPLETE")
        self.assertEqual(result["eligible_sources"], ["hot"])
        self.assertEqual(result["optional_source_warnings"][0]["source_key"], "bonus")

    def check_bad_snapshot(self, rule, **changes):
        batch_id = self.create()
        self.complete(batch_id, snapshot(**changes))
        result = self.gate(batch_id)
        self.assertFalse(result["passed"])
        self.assertIn(rule, {r["rule"] for r in result["quality"]["results"] if r["severity"] == "ERROR"})

    def test_required_field_missing_fails_quality(self):
        self.check_bad_snapshot("data.required", title=" ")

    def test_out_of_range_rating_fails_quality(self):
        self.check_bad_snapshot("data.numeric_range", score=11)

    def test_negative_box_office_fails_quality(self):
        self.check_bad_snapshot("data.numeric_range", box_office=-1)

    def test_duplicate_business_key_across_sources_fails(self):
        batch_id = self.create(source(), source("other"))
        self.complete(batch_id)
        self.complete(batch_id, origin="other")
        result = self.gate(batch_id)
        self.assertEqual(result["status"], "REJECTED")
        self.assertIn("duplicate_business_key", self.record_issues(result))

    def test_invalid_date_fails_quality(self):
        self.check_bad_snapshot("data.date_format", release_date="2026-02-30")

    def test_hash_disagreement_fails_quality(self):
        batch_id = self.create()
        self.complete(batch_id)
        with self.conn:
            self.conn.execute("UPDATE collection_staged_records SET content_hash='wrong'")
        result = self.gate(batch_id)
        self.assertEqual(result["status"], "REJECTED")
        self.assertIn("content_hash_mismatch", self.record_issues(result))
        duplicate = self.create()
        row = self.complete(duplicate)
        with self.conn:
            self.conn.execute(
                "UPDATE collection_staged_records SET payload_json=? || substr(payload_json,2) WHERE staged_record_id=?",
                ('{"movie_id":999,', row["staged_record_id"]),
            )
        self.assertIn("noncanonical_candidate_json", self.record_issues(self.gate(duplicate)))

    def test_candidate_without_successful_task_fails(self):
        batch_id = self.create()
        staging.stage_record(self.conn, batch_id, "snapshot", "hot", snapshot())
        result = self.gate(batch_id)
        self.assertEqual(result["status"], "REJECTED")
        self.assertIn("no_successful_task", self.record_issues(result))

    def test_cross_board_movie_passes_and_protected_metric_cannot_change(self):
        first, second = card(), card("want_all", "8", "want", 200)
        for change in (False, True):
            with self.subTest(change=change):
                batch_id = self.create(source("boards", count=2), kind="board")
                self.complete(batch_id, {**first, "director": "Filled"}, origin="boards", kind="board",
                              evidence={"card": first})
                self.complete(batch_id, {**second, "board_metric_value": 100 if change else 200},
                              origin="boards", kind="board", evidence={"card": second})
                result = self.gate(batch_id)
                self.assertEqual(result["passed"], not change)
                if change:
                    self.assertIn("protected_card_fields_changed", self.record_issues(result))
        root = Path(__file__).resolve().parents[1]
        tree = ast.parse((root / "storage.py").read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "BOARD_DETAIL_FIELDS" for t in node.targets
            ):
                self.assertEqual(staging.BOARD_DETAIL_FIELDS, set(ast.literal_eval(node.value)))
                break
        else:
            self.fail("5.2 detail allowlist not found")

    def fail_batch(self, batch_id, reason="worker interrupted"):
        return batch.update_batch_status(self.conn, batch_id, "FAILED", failure_reason=reason)

    def test_resumption_never_retries_succeeded_items(self):
        batch_id = self.create()
        staged = self.complete(batch_id)
        self.fail_batch(batch_id)
        batch.resume_batch(self.conn, batch_id)
        self.assertEqual(staging.get_resumable_items(self.conn, batch_id), [])
        with self.assertRaises(ValueError):
            batch.record_item_attempt(self.conn, batch_id, "hot", "snapshot", staged["item_key"])
        self.assertEqual(staging.get_staged_records(self.conn, batch_id), [staged])

    def test_resumption_recovers_failed_and_interrupted_tasks(self):
        batch_id = self.create(source(count=2))
        for key in ("failed", "running"):
            self.register(batch_id, key)
            batch.record_item_attempt(self.conn, batch_id, "hot", "snapshot", key)
        self.end(batch_id, "failed", "FAILED")
        self.fail_batch(batch_id)
        with self.assertRaises(ValueError):
            staging.stage_record(self.conn, batch_id, "snapshot", "hot", snapshot())
        resumed = batch.resume_batch(self.conn, batch_id)
        self.assertEqual([r["item_status"] for r in resumed["state_history"][-1]["resumed_items"]],
                         ["FAILED", "RUNNING"])
        self.assertEqual(len(batch.get_failed_items(self.conn, batch_id)), 2)
        self.assertEqual({r["last_error"] for r in staging.get_resumable_items(self.conn, batch_id)},
                         {"request failed", "worker interrupted"})

    def test_retry_attempts_and_payload_are_persisted(self):
        batch_id = self.create()
        self.register(batch_id, "one")
        batch.record_item_attempt(self.conn, batch_id, "hot", "snapshot", "one")
        self.end(batch_id, "one", "FAILED")
        self.fail_batch(batch_id)
        batch.resume_batch(self.conn, batch_id)
        self.complete(batch_id, key="one")
        item, = batch.get_batch_items(self.conn, batch_id)
        self.assertEqual((item["attempts"], item["item_status"], item["payload_json"], item["last_error"]),
                         (2, "SUCCEEDED", snapshot(), "request failed"))

    def test_resumption_requires_fresh_gate_acceptance(self):
        batch_id = self.create()
        self.complete(batch_id)
        first = self.gate(batch_id)
        self.fail_batch(batch_id, "downstream interrupted")
        batch.resume_batch(self.conn, batch_id)
        self.assertIsNone(staging.get_batch_validation_result(self.conn, batch_id))
        self.assertIsNone(batch.get_batch(self.conn, batch_id)["candidate_hash"])
        staging.stage_record(self.conn, batch_id, "snapshot", "hot", snapshot(title="new observation"))
        second = self.gate(batch_id)
        self.assertTrue(second["passed"])
        self.assertNotEqual(second["candidate_hash"], first["candidate_hash"])

    def test_candidate_mutation_invalidates_previous_result(self):
        batch_id = self.create(quality_result={"stale": True}, candidate_hash="old")
        self.assertEqual(batch.get_batch(self.conn, batch_id)["candidate_hash"], "old")
        self.complete(batch_id)
        info = batch.get_batch(self.conn, batch_id)
        self.assertIsNone(info["quality_result"])
        self.assertIsNone(info["candidate_hash"])

    def test_resume_failure_cannot_leave_half_written_state(self):
        batch_id = self.create()
        self.register(batch_id, "running")
        batch.record_item_attempt(self.conn, batch_id, "hot", "snapshot", "running")
        self.fail_batch(batch_id)
        before, items = batch.get_batch(self.conn, batch_id), batch.get_batch_items(self.conn, batch_id)
        self.conn.execute("""
            CREATE TRIGGER stop_resume BEFORE UPDATE ON collection_batch_items
            BEGIN SELECT RAISE(ABORT, 'injected resume failure'); END
        """)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "injected resume failure"):
            batch.resume_batch(self.conn, batch_id)
        self.assertEqual(batch.get_batch(self.conn, batch_id), before)
        self.assertEqual(batch.get_batch_items(self.conn, batch_id), items)

    def test_cannot_bypass_gate_using_legacy_status_api(self):
        batch_id = self.create()
        batch.update_batch_status(self.conn, batch_id, "VALIDATING")
        with self.assertRaisesRegex(ValueError, "evaluate_batch_gate"):
            batch.update_batch_status(self.conn, batch_id, "PASSED", quality_result={"passed": True})
        self.assertEqual(batch.get_batch(self.conn, batch_id)["batch_status"], "VALIDATING")

    def test_quality_error_and_blocking_warning_reject_batch(self):
        for row, expected_reason in ((snapshot(score="bad"), "candidate_quality_errors"),
                                     (snapshot(box_first_week=150), "blocking_warnings")):
            with self.subTest(expected_reason=expected_reason):
                batch_id = self.create()
                self.complete(batch_id, row)
                result = self.gate(batch_id)
                self.assertIn(expected_reason, result["reasons"])
                self.assertEqual(batch.get_batch(self.conn, batch_id)["batch_status"], "REJECTED")

    def test_complete_valid_batch_passes_with_persisted_result(self):
        batch_id = self.create()
        self.complete(batch_id, snapshot(score=0))
        result = self.gate(batch_id)
        self.assertTrue(result["passed"])
        self.assertGreater(result["quality"]["warning_count"], 0)
        self.assertEqual(staging.get_batch_validation_result(self.conn, batch_id), result)
        stored = batch.get_batch(self.conn, batch_id)
        self.assertEqual(stored["batch_status"], "PASSED")
        self.assertEqual(stored["candidate_hash"], result["candidate_hash"])
        strict = self.create()
        self.complete(strict, snapshot(score=0))
        self.assertEqual(self.gate(strict, strict=True)["status"], "REJECTED")

    def test_rejected_is_terminal(self):
        batch_id = self.create()
        self.assertEqual(self.gate(batch_id)["status"], "REJECTED")
        with self.assertRaises(ValueError):
            batch.resume_batch(self.conn, batch_id)
        with self.assertRaises(ValueError):
            staging.stage_record(self.conn, batch_id, "snapshot", "hot", snapshot())

    def test_published_cannot_revalidate_or_be_modified(self):
        batch_id = self.create()
        self.complete(batch_id)
        self.gate(batch_id)
        batch.update_batch_status(self.conn, batch_id, "PUBLISHED")
        with self.assertRaises(ValueError):
            self.gate(batch_id)
        with self.assertRaises(ValueError):
            batch.record_source_manifest(self.conn, batch_id, {"version": 1, "sources": []})
        with self.assertRaises(ValueError):
            staging.stage_record(self.conn, batch_id, "snapshot", "hot", snapshot(title="late"))

    def test_gate_state_and_metadata_rollback_together(self):
        batch_id = self.create()
        staged = self.complete(batch_id)
        before = batch.get_batch(self.conn, batch_id)
        self.conn.execute("""
            CREATE TRIGGER stop_gate BEFORE UPDATE ON collection_batches
            WHEN NEW.batch_status='PASSED'
            BEGIN SELECT RAISE(ABORT, 'injected gate failure'); END
        """)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "injected gate failure"):
            self.gate(batch_id)
        self.assertEqual(batch.get_batch(self.conn, batch_id), before)
        self.assertEqual(staging.get_staged_records(self.conn, batch_id), [staged])
        self.assertFalse(self.conn.in_transaction)

        # A failure after the task's success update must undo that update as well.
        second = self.create()
        self.register(second, "one")
        batch.record_item_attempt(self.conn, second, "hot", "snapshot", "one")
        self.conn.execute("""
            CREATE TRIGGER stop_stage BEFORE INSERT ON collection_staged_records
            BEGIN SELECT RAISE(ABORT, 'injected staging failure'); END
        """)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "injected staging failure"):
            staging.record_candidate_success(self.conn, second, "snapshot", "hot", "one", snapshot())
        item, = batch.get_batch_items(self.conn, second)
        self.assertEqual((item["item_status"], item["attempts"], item["payload_json"]), ("RUNNING", 1, None))
        self.assertEqual(staging.get_staged_records(self.conn, second), [])


if __name__ == "__main__":
    unittest.main()
