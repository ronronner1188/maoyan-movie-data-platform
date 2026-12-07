import sqlite3
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from uuid import UUID

import batch


class BatchTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.conn = sqlite3.connect(self.root / "batch.sqlite3")
        self.addCleanup(self.conn.close)
        batch.initialize_batch_schema(self.conn)

    def create(self, **options):
        return batch.create_batch(self.conn, options.pop("task_type", "snapshot"), **options)

    def collecting(self):
        batch_id = self.create()["batch_id"]
        batch.update_batch_status(self.conn, batch_id, "COLLECTING")
        return batch_id

    def publish_state(self, batch_id):
        for status in ("VALIDATING", "PASSED", "PUBLISHED"):
            batch.update_batch_status(self.conn, batch_id, status)

    def register(self, batch_id, **options):
        return batch.register_batch_item(self.conn, batch_id, "hot", "detail", "10", **options)

    def attempt(self, batch_id):
        return batch.record_item_attempt(self.conn, batch_id, "hot", "detail", "10")

    def result(self, batch_id, status, **options):
        return batch.update_batch_item(self.conn, batch_id, "hot", "detail", "10", status, **options)

    def test_create_batch(self):
        created = self.create(snapshot_date=date(2026, 11, 11))
        self.assertEqual(batch.get_batch(self.conn, created["batch_id"]), created)
        self.assertEqual(created["batch_status"], "CREATED")
        self.assertEqual(created["snapshot_date"], "2026-11-11")
        self.assertIsNone(created["expected_count"])
        self.assertEqual((created["actual_count"], created["success_count"], created["failed_count"]), (0, 0, 0))
        self.assertIsNone(created["completed_at"])
        self.assertEqual(datetime.fromisoformat(created["created_at"]).utcoffset().total_seconds(), 0)

    def test_batch_ids_are_unique(self):
        ids = [self.create()["batch_id"] for _ in range(20)]
        self.assertEqual(len(set(ids)), 20)
        self.assertTrue(all(UUID(i).version == 4 for i in ids))

    def test_normal_batch_transitions(self):
        created = self.create()
        batch_id = created["batch_id"]
        started = batch.update_batch_status(self.conn, batch_id, "COLLECTING", expected_count=2)
        self.assertGreaterEqual(started["updated_at"], created["updated_at"])
        batch.update_batch_status(self.conn, batch_id, "VALIDATING")
        batch.update_batch_status(self.conn, batch_id, "PASSED", candidate_hash="validated")
        with self.assertRaises(ValueError):
            batch.update_batch_status(self.conn, batch_id, "PUBLISHED", candidate_hash="changed")
        batch.update_batch_status(self.conn, batch_id, "PUBLISHED")
        final = batch.get_batch(self.conn, batch_id)
        self.assertEqual([event["status"] for event in final["state_history"]],
                         ["CREATED", "COLLECTING", "VALIDATING", "PASSED", "PUBLISHED"])
        self.assertEqual(final["completed_at"], final["updated_at"])
        self.assertEqual(final["expected_count"], 2)
        self.assertEqual(final["candidate_hash"], "validated")

    def test_invalid_batch_transition_is_rejected_without_mutation(self):
        created = self.create()
        for invalid in ("VALIDATING", "PUBLISHED", "CREATED", "OTHER"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                batch.update_batch_status(self.conn, created["batch_id"], invalid)
        self.assertEqual(batch.get_batch(self.conn, created["batch_id"]), created)
        self.assertFalse(self.conn.in_transaction)

    def test_published_batch_cannot_change_or_publish_again(self):
        batch_id = self.collecting()
        self.publish_state(batch_id)
        before = batch.get_batch(self.conn, batch_id)
        for new_state in ("PUBLISHED", "FAILED", "COLLECTING"):
            with self.subTest(new_state=new_state), self.assertRaises(ValueError):
                batch.update_batch_status(self.conn, batch_id, new_state, candidate_hash="different")
        self.assertEqual(batch.get_batch(self.conn, batch_id), before)

    def test_rejected_cannot_resume(self):
        batch_id = self.collecting()
        batch.update_batch_status(self.conn, batch_id, "VALIDATING")
        batch.update_batch_status(self.conn, batch_id, "REJECTED", quality_result={"errors": 1})
        with self.assertRaises(ValueError):
            batch.resume_batch(self.conn, batch_id)
        with self.assertRaises(ValueError):
            batch.update_batch_status(self.conn, batch_id, "COLLECTING")
        self.assertEqual(batch.get_batch(self.conn, batch_id)["batch_status"], "REJECTED")

    def test_failed_requires_explicit_resume_and_preserves_history(self):
        batch_id = self.collecting()
        self.register(batch_id)
        self.attempt(batch_id)
        batch.update_batch_status(self.conn, batch_id, "FAILED",
                                  failure_stage="download", failure_reason="interrupted")
        with self.assertRaises(ValueError):
            batch.update_batch_status(self.conn, batch_id, "COLLECTING")
        resumed = batch.resume_batch(self.conn, batch_id)
        self.assertEqual(resumed["batch_status"], "COLLECTING")
        self.assertEqual(resumed["failure_reason"], "interrupted")
        self.assertEqual(resumed["state_history"][-2]["failure_stage"], "download")
        self.assertIsNone(resumed["completed_at"])
        item, = batch.get_failed_items(self.conn, batch_id)
        self.assertEqual((item["attempts"], item["last_error"]), (1, "interrupted"))
        retried = self.attempt(batch_id)
        self.assertEqual(retried["attempts"], 2)
        batch.update_batch_status(self.conn, batch_id, "FAILED", failure_reason="second failure")
        second = batch.resume_batch(self.conn, batch_id)
        self.assertEqual([e["failure_reason"] for e in second["state_history"] if e["status"] == "FAILED"],
                         ["interrupted", "second failure"])

    def test_register_task(self):
        item = self.register(self.create()["batch_id"], evidence={"page": 1})
        self.assertEqual((item["item_status"], item["attempts"]), ("PENDING", 0))
        self.assertEqual(item["evidence_json"], {"page": 1})
        self.assertIsNone(item["payload_json"])

    def test_re_register_same_task_preserves_identity_and_result(self):
        batch_id = self.collecting()
        first = self.register(batch_id)
        self.attempt(batch_id)
        self.result(batch_id, "SUCCEEDED", payload={"title": "sample"})
        repeated = self.register(batch_id, evidence={"origin": "replay"})
        self.assertEqual(repeated["item_id"], first["item_id"])
        self.assertEqual((repeated["item_status"], repeated["attempts"]), ("SUCCEEDED", 1))
        self.assertEqual(repeated["payload_json"], {"title": "sample"})
        self.assertEqual(repeated["evidence_json"], {"origin": "replay"})
        self.assertEqual(len(batch.get_batch_items(self.conn, batch_id)), 1)

    def test_same_task_is_independent_between_batches(self):
        left, right = self.collecting(), self.collecting()
        item_left, item_right = self.register(left), self.register(right)
        self.assertNotEqual(item_left["item_id"], item_right["item_id"])
        self.attempt(left)
        self.assertEqual(batch.get_batch_items(self.conn, right)[0]["attempts"], 0)
        with self.assertRaises(KeyError):
            batch.update_batch_item(self.conn, right, "hot", "detail", "missing", "SKIPPED")

    def test_attempt_count_only_changes_when_attempt_starts(self):
        batch_id = self.collecting()
        self.register(batch_id)
        with self.assertRaises(ValueError):
            self.result(batch_id, "SUCCEEDED", payload={})
        self.assertEqual(self.attempt(batch_id)["attempts"], 1)
        with self.assertRaises(ValueError):
            self.attempt(batch_id)
        failed = self.result(batch_id, "FAILED", last_error="timeout")
        self.assertEqual(failed["attempts"], 1)
        self.assertEqual(self.register(batch_id)["attempts"], 1)
        self.assertEqual(self.attempt(batch_id)["attempts"], 2)
        self.assertEqual(self.result(batch_id, "SUCCEEDED", payload={})["attempts"], 2)
        record = batch.get_batch(self.conn, batch_id)
        self.assertEqual((record["actual_count"], record["success_count"], record["failed_count"]), (1, 1, 0))

    def test_failure_record_can_be_queried(self):
        batch_id = self.collecting()
        self.register(batch_id)
        self.attempt(batch_id)
        self.result(batch_id, "FAILED", last_error="timeout", evidence={"attempt": 1})
        item, = batch.get_failed_items(self.conn, batch_id)
        self.assertEqual((item["last_error"], item["evidence_json"]), ("timeout", {"attempt": 1}))
        batch.update_batch_status(self.conn, batch_id, "FAILED", failure_reason="blocked")
        record = batch.get_batch(self.conn, batch_id)
        self.assertEqual((record["failure_stage"], record["failure_reason"]), ("COLLECTING", "blocked"))
        self.assertEqual(record["failed_count"], 1)

    def test_success_payload_and_evidence_are_persisted(self):
        batch_id = self.collecting()
        self.register(batch_id)
        self.attempt(batch_id)
        report = {"movie_id": 10, "title": "sample"}
        self.result(batch_id, "SUCCEEDED", payload=report, evidence={"source": "fixture"})
        item, = batch.get_batch_items(self.conn, batch_id)
        self.assertEqual(item["payload_json"], report)
        self.assertEqual(item["evidence_json"], {"source": "fixture"})
        self.assertEqual(batch.get_failed_items(self.conn, batch_id), [])

    def test_json_round_trip_and_invalid_json_rejection(self):
        values = {"scope": {"city": 134, "lists": ["hot"]}, "sources": [{"page": 1, "next": None}]}
        created = self.create(target_scope=values["scope"], source_manifest=values["sources"])
        batch_id = created["batch_id"]
        self.assertEqual(created["target_scope"], values["scope"])
        self.assertEqual(created["source_manifest"], values["sources"])
        batch.update_batch_status(self.conn, batch_id, "COLLECTING")
        batch.update_batch_status(self.conn, batch_id, "VALIDATING")
        with self.assertRaises(ValueError):
            batch.update_batch_status(self.conn, batch_id, "PASSED", quality_result={"bad": float("nan")})
        self.assertEqual(batch.get_batch(self.conn, batch_id)["batch_status"], "VALIDATING")
        report = {"errors": 0, "rules": ["range"]}
        passed = batch.update_batch_status(self.conn, batch_id, "PASSED", quality_result=report, candidate_hash="abc")
        self.assertEqual(passed["quality_result"], report)
        self.assertEqual(passed["candidate_hash"], "abc")
        with self.assertRaises(sqlite3.IntegrityError), self.conn:
            self.conn.execute("UPDATE collection_batches SET target_scope='not JSON' WHERE batch_id=?", (batch_id,))

    def test_foreign_keys_are_enabled_and_protect_orphans(self):
        self.assertEqual(self.conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        with self.assertRaises(sqlite3.IntegrityError):
            self.create(parent_batch_id="missing")
        with self.assertRaises(sqlite3.IntegrityError), self.conn:
            self.conn.execute("""
                INSERT INTO collection_batch_items
                    (batch_id,source_key,item_kind,item_key,item_status,created_at,updated_at)
                VALUES ('orphan','s','k','a','PENDING','now','now')
            """)
        self.assertEqual(self.conn.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_schema_initialization_is_idempotent_and_respects_outer_rollback(self):
        existing = self.create()
        batch.initialize_batch_schema(self.conn)
        self.assertEqual(batch.get_batch(self.conn, existing["batch_id"]), existing)
        self.conn.execute("BEGIN")
        transient = self.create()
        self.assertTrue(self.conn.in_transaction)
        batch.initialize_batch_schema(self.conn)
        self.conn.rollback()
        self.assertIsNone(batch.get_batch(self.conn, transient["batch_id"]))

    def test_migration_is_atomic_on_index_error_and_detects_conflict(self):
        with sqlite3.connect(self.root / "fresh.sqlite3") as fresh:
            self.addCleanup(fresh.close)
            fresh.execute("CREATE TABLE movies_snapshot (id INTEGER PRIMARY KEY)")

            def deny_index(action, name, *_):
                if action == sqlite3.SQLITE_CREATE_INDEX and name == "idx_collection_batches_parent":
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            fresh.set_authorizer(deny_index)
            try:
                with self.assertRaises(sqlite3.DatabaseError):
                    batch.initialize_batch_schema(fresh)
            finally:
                fresh.set_authorizer(None)
            objects = lambda: fresh.execute("SELECT name FROM sqlite_master ORDER BY name").fetchall()
            self.assertEqual(objects(), [("movies_snapshot",)])
            fresh.execute("CREATE TABLE collection_batch_items (legacy_id INTEGER)")
            with self.assertRaisesRegex(sqlite3.OperationalError, "Conflicting batch schema"):
                batch.initialize_batch_schema(fresh)
            self.assertEqual(objects(), [("collection_batch_items",), ("movies_snapshot",)])

    def test_published_tasks_are_immutable(self):
        batch_id = self.collecting()
        self.register(batch_id)
        self.attempt(batch_id)
        self.result(batch_id, "SUCCEEDED", payload={"done": True})
        self.publish_state(batch_id)
        before = batch.get_batch_items(self.conn, batch_id)
        for fn in (
            lambda: self.register(batch_id, evidence={"changed": True}),
            lambda: self.attempt(batch_id),
            lambda: self.result(batch_id, "FAILED", last_error="changed"),
        ):
            with self.assertRaises(ValueError):
                fn()
        self.assertEqual(batch.get_batch_items(self.conn, batch_id), before)

    def test_nonexistent_batch_cannot_register_task(self):
        with self.assertRaises(KeyError):
            self.register("missing")
        self.assertEqual(self.conn.execute("SELECT count(*) FROM collection_batch_items").fetchone()[0], 0)

    def test_list_batches_and_failed_tasks_can_be_filtered(self):
        base = self.collecting()
        self.register(base)
        self.attempt(base)
        self.result(base, "FAILED", last_error="fixture failure")
        child = self.create(task_type="board", parent_batch_id=base)
        self.assertEqual([b["batch_id"] for b in batch.list_batches(self.conn, status="COLLECTING")], [base])
        self.assertEqual(batch.list_batches(self.conn, task_type="board", parent_batch_id=base), [child])
        self.assertEqual([item["item_key"] for item in batch.get_failed_items(self.conn, base)], ["10"])
        self.assertEqual(batch.get_failed_items(self.conn, child["batch_id"]), [])


if __name__ == "__main__":
    unittest.main()
