import csv
import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import batch
import publisher
import staging


DAY = "2026-11-11"
OLD = "2026-11-10"

FORMAL_SCHEMA = """
CREATE TABLE movies_snapshot (
    id INTEGER PRIMARY KEY AUTOINCREMENT, movie_id INTEGER NOT NULL, snapshot_date TEXT NOT NULL,
    title TEXT, score REAL, film_type TEXT, country TEXT, release_date TEXT, box_office REAL,
    box_raw TEXT, want_count INTEGER, director TEXT, star TEXT, duration INTEGER, film_url TEXT,
    category TEXT, crawl_time TEXT DEFAULT CURRENT_TIMESTAMP, box_first_week REAL, yesterday_rank INTEGER,
    score_count INTEGER, UNIQUE(movie_id,snapshot_date)
);
CREATE TABLE movies_board (
    id INTEGER PRIMARY KEY AUTOINCREMENT, movie_id INTEGER NOT NULL, board_type TEXT NOT NULL,
    board_name TEXT, board_rank TEXT, board_metric TEXT, board_metric_value REAL, title TEXT,
    score REAL, film_type TEXT, country TEXT, release_date TEXT, duration INTEGER,
    box_office REAL, box_first_week REAL, box_raw TEXT, yesterday_rank INTEGER,
    want_count INTEGER, score_count INTEGER, director TEXT, star TEXT, film_url TEXT,
    fetch_date TEXT, UNIQUE(movie_id,board_type)
);
CREATE VIEW movies_latest AS SELECT * FROM movies_snapshot
WHERE snapshot_date=(SELECT MAX(snapshot_date) FROM movies_snapshot);
"""


def snapshot(movie_id=10, day=DAY, **changes):
    return {"movie_id": movie_id, "snapshot_date": day, "title": "New film",
            "release_date": "2026-09-30", "category": "hot", "score": 8.5,
            "duration": 90, "score_count": 8, "want_count": 23,
            "box_office": 100, "box_first_week": 40, **changes}


def card(movie_id=10, board_type="daily_box", rank="3", metric="box_daily", value=100, **changes):
    return {"movie_id": movie_id, "board_type": board_type, "board_name": board_type,
            "board_rank": rank, "board_metric": metric, "board_metric_value": value,
            "fetch_date": DAY, "title": "Board film", "score": 8.0, "release_date": "2026-09-30",
            "duration": 90, "film_type": "Drama", "country": "CN", "director": "Director",
            "star": "Actor", "box_office": 100, "box_first_week": 40, **changes}


class PublisherTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db_path = self.root / "fixture.sqlite3"
        self.exports = self.root / "exports"
        self.conn = sqlite3.connect(self.db_path)
        self.addCleanup(self.conn.close)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(FORMAL_SCHEMA)
        publisher.initialize_publication_schema(self.conn)
        with self.conn:
            self.insert("movies_snapshot", snapshot(30, OLD, title="Historical"))
            self.insert("movies_snapshot", snapshot(31, title="Previous"))
            self.insert("movies_board", card(board_rank="11", director="Kept director", star="Kept star"))
            self.insert("movies_board", card(11, board_rank="12", title="Old board member"))
            self.insert("movies_board", card(10, "want_all", "6", "want", 150, director="Other source"))
            self.insert("movies_board", card(19, "na_box", "2", "box_weekly", 44))

    def insert(self, table, row):
        self.conn.execute(f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join('?' for _ in row)})",
                          tuple(row.values()))

    def rows(self, table="movies_snapshot"):
        return [dict(r) for r in self.conn.execute(f"SELECT * FROM {table} ORDER BY id")]

    def new_batch(self, rows=(), *, kind="snapshot", scope=None, sources=None, target_date=DAY):
        if scope is None:
            scope = {"snapshot_date": target_date} if kind == "snapshot" else {"board_types": ["daily_box"]}
        if sources is None:
            sources = [{"source_key": "fixture", "expected_count": len(rows)}]
        return batch.create_batch(
            self.conn, kind, target_scope=scope,
            snapshot_date=target_date if kind == "snapshot" else None,
            source_manifest={"version": 1, "sources": sources},
        )["batch_id"]

    def stage(self, batch_id, row, *, kind="snapshot", source="fixture", evidence=None):
        key = staging.staged_record_key(kind, row)
        batch.register_batch_item(self.conn, batch_id, source, kind, key)
        batch.record_item_attempt(self.conn, batch_id, source, kind, key)
        if evidence is None and kind == "board":
            evidence = {"card": row}
        staging.record_candidate_success(self.conn, batch_id, kind, source, key, row, evidence=evidence)

    def prepare(self, rows=None, *, kind="snapshot", scope=None, sources=None, target_date=DAY):
        rows = [snapshot(day=target_date)] if rows is None else rows
        batch_id = self.new_batch(rows, kind=kind, scope=scope, sources=sources, target_date=target_date)
        batch.update_batch_status(self.conn, batch_id, "COLLECTING")
        for row in rows:
            self.stage(batch_id, row, kind=kind)
        receipt = staging.evaluate_batch_gate(self.conn, batch_id)
        self.assertTrue(receipt["passed"], receipt["reasons"])
        return batch_id

    def empty_scope(self, *, evidence=True, scope=None, kind="snapshot"):
        source = {"source_key": "fixture", "expected_count": 0}
        if evidence:
            source["completion_evidence"] = {
                "kind": "source_end", "source_ref": "fixture:empty", "terminal_marker": "end", "item_keys": [],
            }
            batch_id = self.prepare([], kind=kind, scope=scope, sources=[source])
        else:
            batch_id = self.new_batch([], kind=kind, scope=scope, sources=[source])
            batch.update_batch_status(self.conn, batch_id, "COLLECTING")
            batch.register_batch_item(self.conn, batch_id, "fixture", "list", "list-request")
            batch.record_item_attempt(self.conn, batch_id, "fixture", "list", "list-request")
            batch.update_batch_item(self.conn, batch_id, "fixture", "list", "list-request", "SUCCEEDED", payload={})
            self.assertTrue(staging.evaluate_batch_gate(self.conn, batch_id)["passed"])
        return batch_id

    def publish(self, batch_id, **options):
        return publisher.publish_batch(self.conn, batch_id, self.exports, **options)

    def recover(self, batch_id):
        return publisher.recover_publication(self.conn, batch_id, self.exports)

    def validation(self, batch_id, **options):
        return publisher.validate_before_publish(self.conn, batch_id, **options)

    def version(self, batch_id):
        return self.exports / f"batch_{batch_id}"

    def current(self):
        return (self.exports / "current.json").read_bytes()

    def file_json(self, path):
        return json.loads(path.read_bytes())

    def test_passed_batch_is_rechecked_without_writing(self):
        batch_id = self.prepare()
        before = self.rows()
        result = self.validation(batch_id)
        self.assertTrue(result["passed"], result)
        self.assertEqual(result["candidate_hash"], batch.get_batch(self.conn, batch_id)["candidate_hash"])
        self.assertIsNone(publisher.get_publication(self.conn, batch_id))
        self.assertEqual(self.rows(), before)
        self.assertFalse(self.exports.exists())

    def test_missing_created_collecting_validating_and_rejected_cannot_publish(self):
        before = self.rows()
        cases = [("missing", "batch_not_found"), (self.new_batch(), "batch_not_passed")]
        active = self.new_batch()
        batch.update_batch_status(self.conn, active, "COLLECTING")
        cases.append((active, "batch_not_passed"))
        validating = self.new_batch()
        batch.update_batch_status(self.conn, validating, "COLLECTING")
        batch.update_batch_status(self.conn, validating, "VALIDATING")
        cases.append((validating, "batch_not_passed"))
        rejected = self.new_batch(sources=[{"source_key": "fixture", "expected_count": 1}])
        batch.update_batch_status(self.conn, rejected, "COLLECTING")
        self.assertFalse(staging.evaluate_batch_gate(self.conn, rejected)["passed"])
        cases.append((rejected, "batch_not_passed"))
        for batch_id, error in cases:
            with self.subTest(batch_id=batch_id):
                self.assertIn(error, self.validation(batch_id)["errors"])
                with self.assertRaises(publisher.PublicationError):
                    self.publish(batch_id)
        self.assertEqual(self.rows(), before)
        self.assertEqual(publisher.list_publications(self.conn), [])

    def test_published_validation_fails_and_duplicate_returns_status(self):
        batch_id = self.prepare()
        self.publish(batch_id)
        self.assertIn("batch_not_passed", self.validation(batch_id)["errors"])
        self.assertEqual(self.publish(batch_id)["outcome"], "ALREADY_COMPLETE")

    def test_batch_cannot_be_manually_marked_published(self):
        batch_id = self.prepare()
        with self.assertRaisesRegex(ValueError, "formal SQLite transaction"):
            batch.update_batch_status(self.conn, batch_id, "PUBLISHED")
        self.assertEqual(batch.get_batch(self.conn, batch_id)["batch_status"], "PASSED")

    def test_content_hash_and_recomputed_candidate_tampering_are_blocked(self):
        for sql in ("UPDATE collection_staged_records SET content_hash='wrong'",
                    "UPDATE collection_staged_records SET payload_json=json_set(payload_json,'$.title','changed')"):
            with self.subTest(sql=sql):
                batch_id = self.prepare()
                with self.conn:
                    self.conn.execute(sql + " WHERE batch_id=?", (batch_id,))
                self.assertIn("candidate_hash_changed", self.validation(batch_id)["errors"])
                self.assertIn("candidate_quality_errors", self.validation(batch_id)["errors"])

    def test_forged_candidate_receipt_or_result_cannot_pass(self):
        batch_id = self.prepare()
        with self.conn:
            self.conn.execute("UPDATE collection_batches SET candidate_hash='wrong' WHERE batch_id=?", (batch_id,))
        self.assertIn("candidate_hash_changed", self.validation(batch_id)["errors"])
        next_id = self.prepare()
        with self.conn:
            self.conn.execute("""
                UPDATE collection_batches
                SET quality_result=json_set(quality_result,'$.quality.error_count',7) WHERE batch_id=?
            """, (next_id,))
        self.assertIn("quality_receipt_changed", self.validation(next_id)["errors"])

    def test_source_task_or_range_change_after_acceptance_blocks(self):
        for sql, expected in (
            ("UPDATE collection_batches SET source_manifest=json_set(source_manifest,'$.sources[0].expected_count',2)",
             "source_completeness_failed"),
            ("UPDATE collection_batch_items SET item_status='RUNNING'", "source_completeness_failed"),
            ("UPDATE collection_batch_items SET item_status='FAILED'", "source_completeness_failed"),
            ("UPDATE collection_batch_items SET attempts=attempts+1", "gate_inputs_changed"),
        ):
            with self.subTest(sql=sql):
                batch_id = self.prepare()
                with self.conn:
                    self.conn.execute(sql + " WHERE batch_id=?", (batch_id,))
                self.assertIn(expected, self.validation(batch_id)["errors"])

    def test_undefined_target_and_out_of_scope_board_are_blocked(self):
        self.assertIn("invalid_target_scope", self.validation(self.prepare(scope={}))["errors"])
        row = card(board_type="want_all", metric="want")
        batch_id = self.prepare([row], kind="board", scope={"board_types": ["daily_box"]})
        self.assertIn("candidate_outside_authorized_scope", self.validation(batch_id)["errors"])
        with self.assertRaises(publisher.PublicationError):
            self.publish(batch_id)

    def test_snapshot_replaces_target_date_and_keeps_historical_rows(self):
        old = self.rows()[0]
        result = self.publish(self.prepare([snapshot(10), snapshot(11)]))
        self.assertEqual(result["publication_status"], "COMPLETE")
        self.assertEqual(self.rows()[0], old)
        self.assertEqual([row["movie_id"] for row in self.rows()], [30, 10, 11])
        self.assertEqual([row[0] for row in self.conn.execute("SELECT movie_id FROM movies_latest ORDER BY movie_id")],
                         [10, 11])

    def test_board_replaces_only_authorized_types(self):
        before = self.rows("movies_board")
        result = self.publish(self.prepare([card()], kind="board"))
        self.assertEqual(result["publication_status"], "COMPLETE")
        self.assertEqual([r for r in self.rows("movies_board") if r["board_type"] != "daily_box"], before[2:])
        self.assertEqual([r["movie_id"] for r in self.rows("movies_board") if r["board_type"] == "daily_box"], [10])

    def test_cross_board_movie_stays_independent(self):
        rows = [card(), card(board_type="want_all", rank="8", metric="want", value=200)]
        self.publish(self.prepare(rows, kind="board", scope={"board_types": ["want_all", "daily_box"]}))
        actual = {r["board_type"]: r for r in self.rows("movies_board") if r["movie_id"] == 10}
        for row in rows:
            self.assertEqual({f: actual[row["board_type"]][f] for f in staging.BOARD_PROTECTED},
                             {f: row[f] for f in staging.BOARD_PROTECTED})
        self.assertEqual(len(actual), 2)

    def test_existing_details_survive_null_empty_and_whitespace(self):
        for incoming in (None, "", " \t "):
            with self.subTest(incoming=incoming):
                batch_id = self.prepare([card(director=incoming, star=incoming)], kind="board")
                result = self.publish(batch_id)
                daily = next(row for row in self.rows("movies_board") if row["board_type"] == "daily_box")
                self.assertEqual((daily["director"], daily["star"]), ("Kept director", "Kept star"))
                self.assertEqual(result["export_payload"][0]["director"], "Kept director")
                self.assertTrue(any(x["field"] == "director" for x in result["detail_conflicts"]))

    def test_conflicting_cross_board_details_are_recorded_without_guessing(self):
        incoming = card(board_type="word_mouth", metric="score", value=8.5, director="")
        result = self.publish(self.prepare([incoming], kind="board", scope={"board_types": ["word_mouth"]}))
        row, = result["export_payload"]
        self.assertEqual(row["director"], "")
        issue, = [x for x in result["detail_conflicts"] if x["field"] == "director"]
        self.assertEqual(issue["prior_values"], {"daily_box": "Kept director", "want_all": "Other source"})

    def test_empty_scope_defaults_to_denial_and_requires_source_proof(self):
        old = self.rows()
        proven = self.empty_scope()
        unproven = self.empty_scope(evidence=False)
        for batch_id, options in ((proven, {}), (unproven, {"allow_empty": True})):
            with self.subTest(batch_id=batch_id):
                self.assertIn("unproven_or_unauthorized_empty_partition",
                              self.validation(batch_id, **options)["errors"])
                with self.assertRaises(publisher.PublicationError):
                    self.publish(batch_id, **options)
        self.assertEqual(self.rows(), old)

    def test_explicit_empty_scope_replaces_only_proven_date(self):
        history = self.rows()[0]
        batch_id = self.empty_scope()
        result = self.publish(batch_id, allow_empty=True)
        self.assertEqual(self.rows(), [history])
        self.assertEqual(self.file_json(self.version(batch_id) / "latest.json"), [])
        self.assertEqual(result["publication_status"], "COMPLETE")

    def test_duplicate_business_keys_are_rejected(self):
        row = snapshot()
        batch_id = self.new_batch(sources=[{"source_key": "fixture", "expected_count": 1},
                                           {"source_key": "second", "expected_count": 1}])
        batch.update_batch_status(self.conn, batch_id, "COLLECTING")
        self.stage(batch_id, row)
        self.stage(batch_id, row, source="second")
        self.assertFalse(staging.evaluate_batch_gate(self.conn, batch_id)["passed"])
        before = self.rows()
        with self.assertRaises(publisher.PublicationError):
            self.publish(batch_id)
        self.assertEqual(self.rows(), before)

    def assert_rolled_back(self, batch_id, before, table="movies_snapshot"):
        self.assertEqual(self.rows(table), before)
        batch_state = batch.get_batch(self.conn, batch_id)
        self.assertEqual(batch_state["batch_status"], "PASSED")
        state = publisher.get_publication(self.conn, batch_id)
        self.assertEqual(state["publication_status"], "FAILED")
        self.assertIsNone(state["published_at"])
        self.assertIsNotNone(state["error_message"])
        self.assertFalse(self.exports.exists())

    def test_rollback_after_delete(self):
        batch_id, prior = self.prepare(), self.rows()
        def after_delete(conn, scope, payloads):
            conn.execute("DELETE FROM movies_snapshot WHERE snapshot_date=?", (DAY,))
            raise RuntimeError("after delete")
        with patch.object(publisher, "_replace_scope", side_effect=after_delete):
            with self.assertRaisesRegex(publisher.PublicationError, "after delete"):
                self.publish(batch_id)
        self.assert_rolled_back(batch_id, prior)

    def test_mid_insert_snapshot_and_board_failures_roll_back(self):
        for kind, table, rows in (("snapshot", "movies_snapshot", [snapshot(10), snapshot(12)]),
                                  ("board", "movies_board", [card(10), card(12)])):
            with self.subTest(kind=kind):
                batch_id, prior = self.prepare(rows, kind=kind), self.rows(table)
                self.conn.execute(f"""
                    CREATE TRIGGER prevent_second BEFORE INSERT ON {table} WHEN NEW.movie_id=12
                    BEGIN SELECT RAISE(ABORT,'mid insert'); END
                """)
                with self.assertRaisesRegex(publisher.PublicationError, "mid insert"):
                    self.publish(batch_id)
                self.assert_rolled_back(batch_id, prior, table)
                self.conn.execute("DROP TRIGGER prevent_second")

    def test_failed_batch_state_change_rolls_back_business_rows(self):
        batch_id, prior = self.prepare(), self.rows()
        self.conn.execute("""
            CREATE TRIGGER stop_status BEFORE UPDATE ON collection_batches WHEN NEW.batch_status='PUBLISHED'
            BEGIN SELECT RAISE(ABORT,'status write failure'); END
        """)
        with self.assertRaisesRegex(publisher.PublicationError, "status write failure"):
            self.publish(batch_id)
        self.assert_rolled_back(batch_id, prior)

    def test_failed_database_commit_record_update_rolls_back_batch_and_business_rows(self):
        batch_id, prior = self.prepare(), self.rows()
        self.conn.execute("""
            CREATE TRIGGER stop_commit BEFORE UPDATE ON publication_records WHEN NEW.publication_status='DB_COMMITTED'
            BEGIN SELECT RAISE(ABORT,'commit record failure'); END
        """)
        with self.assertRaisesRegex(publisher.PublicationError, "commit record failure"):
            self.publish(batch_id)
        self.assert_rolled_back(batch_id, prior)

    def test_post_write_integrity_check_refuses_changed_candidate(self):
        batch_id, prior = self.prepare(), self.rows()
        self.conn.execute("""
            CREATE TRIGGER modify_new AFTER INSERT ON movies_snapshot
            BEGIN UPDATE movies_snapshot SET title='unexpected' WHERE id=NEW.id; END
        """)
        with self.assertRaisesRegex(publisher.PublicationError, "Written rows differ"):
            self.publish(batch_id)
        self.assert_rolled_back(batch_id, prior)

    def test_preparing_failure_keeps_old_rows_and_has_no_publication(self):
        batch_id, prior = self.prepare(), self.rows()
        self.conn.execute("""
            CREATE TRIGGER stop_prepare BEFORE INSERT ON publication_records
            BEGIN SELECT RAISE(ABORT,'prepare failure'); END
        """)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "prepare failure"):
            self.publish(batch_id)
        self.assertEqual(self.rows(), prior)
        self.assertIsNone(publisher.get_publication(self.conn, batch_id))
        self.assertFalse(self.exports.exists())

    def test_outer_transaction_is_not_committed_or_exported(self):
        batch_id, prior = self.prepare(), self.rows()
        self.conn.execute("BEGIN")
        result = self.publish(batch_id)
        self.assertTrue(self.conn.in_transaction)
        self.assertEqual(result["outcome"], "EXPORT_PENDING")
        self.assertFalse(self.exports.exists())
        with self.assertRaisesRegex(publisher.PublicationError, "caller-owned"):
            self.recover(batch_id)
        self.conn.rollback()
        self.assertEqual(self.rows(), prior)
        self.assertIsNone(publisher.get_publication(self.conn, batch_id))
        self.conn.execute("BEGIN")
        self.publish(batch_id)
        self.conn.commit()
        self.assertEqual(self.recover(batch_id)["publication_status"], "COMPLETE")

    def test_complete_is_immutable_and_never_redoes_business_writes(self):
        batch_id = self.prepare()
        first = self.publish(batch_id)
        before = self.rows()
        with patch.object(publisher, "_replace_scope", side_effect=AssertionError("repeat write")), \
             patch.object(publisher, "_install_version", side_effect=AssertionError("repeat export")):
            second = self.publish(batch_id)
            recovered = self.recover(batch_id)
        self.assertEqual(first["publication_id"], second["publication_id"])
        self.assertEqual((second["outcome"], recovered["outcome"]), ("ALREADY_COMPLETE", "ALREADY_COMPLETE"))
        self.assertEqual(self.rows(), before)
        with self.assertRaises(ValueError):
            staging.stage_record(self.conn, batch_id, "snapshot", "fixture", snapshot())

    def test_committed_repeated_call_only_returns_pending_export(self):
        batch_id = self.prepare()
        self.assertEqual(self.publish(batch_id, export=False)["publication_status"], "DB_COMMITTED")
        with patch.object(publisher, "_replace_scope", side_effect=AssertionError("repeat write")):
            self.assertEqual(self.publish(batch_id)["outcome"], "EXPORT_PENDING")
        self.assertFalse(self.exports.exists())

    def test_failed_publication_is_queryable_and_explicit_retry_reuses_id(self):
        batch_id = self.prepare()
        with patch.object(publisher, "_verify_written", side_effect=RuntimeError("retryable error")):
            with self.assertRaises(publisher.PublicationError):
                self.publish(batch_id)
        prior = publisher.get_publication(self.conn, batch_id)
        self.assertIn("retryable error", prior["error_message"])
        self.assertEqual(self.publish(batch_id)["outcome"], "RETRY_CONFIRMATION_REQUIRED")
        completed = self.publish(batch_id, retry_failed=True)
        self.assertEqual(completed["publication_id"], prior["publication_id"])
        self.assertEqual(len(publisher.list_publications(self.conn)), 1)

    def test_failed_retry_cannot_replace_a_newer_scope(self):
        stale = self.prepare()
        with patch.object(publisher, "_verify_written", side_effect=RuntimeError("retryable")):
            with self.assertRaises(publisher.PublicationError):
                self.publish(stale)
        fresh = self.prepare([snapshot(80)])
        self.publish(fresh)
        with self.assertRaisesRegex(publisher.PublicationError, "no longer matches"):
            self.publish(stale, retry_failed=True)
        self.assertEqual([r["movie_id"] for r in self.rows()], [30, 80])

    def test_version_csv_json_manifest_and_all_hashes(self):
        batch_id = self.prepare()
        result = self.publish(batch_id)
        root = self.version(batch_id)
        rows = self.file_json(root / "latest.json")
        with (root / "latest.csv").open(encoding="utf-8-sig", newline="") as file:
            csv_rows = list(csv.DictReader(file))
        manifest = self.file_json(root / "manifest.json")
        self.assertEqual([row["movie_id"] for row in rows], [10])
        self.assertEqual([int(row["movie_id"]) for row in csv_rows], [10])
        self.assertEqual(rows[0]["title"], csv_rows[0]["title"])
        self.assertTrue({"batch_id", "publication_id", "snapshot_date", "target_scope", "exported_at",
                         "database_candidate_hash", "csv_sha256", "json_sha256", "row_count",
                         "export_schema_version"}.issubset(manifest))
        self.assertEqual(manifest["row_count"], 1)
        for ext in ("csv", "json"):
            self.assertEqual(manifest[f"{ext}_sha256"], hashlib.sha256((root / f"latest.{ext}").read_bytes()).hexdigest())
        self.assertEqual(result["manifest_hash"], hashlib.sha256((root / "manifest.json").read_bytes()).hexdigest())

    def test_multiple_versions_and_publication_history_remain_intact(self):
        first = self.prepare()
        self.publish(first)
        old_files = {f.name: f.read_bytes() for f in self.version(first).iterdir()}
        second = self.prepare([snapshot(20)])
        self.publish(second)
        self.assertNotEqual(self.version(first), self.version(second))
        self.assertEqual({f.name: f.read_bytes() for f in self.version(first).iterdir()}, old_files)
        self.assertEqual(json.loads(self.current())["batch_id"], second)
        self.assertEqual([r["batch_id"] for r in publisher.list_publications(self.conn)], [first, second])

    def test_current_replace_is_atomic_and_after_all_files(self):
        batch_id = self.prepare()
        actual_replace = os.replace
        def check(source, target):
            self.assertEqual(Path(target), self.exports / "current.json")
            self.assertEqual(Path(source).parent.parent, self.exports)
            self.assertEqual({f.name for f in self.version(batch_id).iterdir()},
                             {"latest.csv", "latest.json", "manifest.json"})
            return actual_replace(source, target)
        with patch.object(publisher.os, "replace", side_effect=check) as replace:
            self.publish(batch_id)
        self.assertEqual(replace.call_count, 1)

    def previous_version(self):
        batch_id = self.prepare()
        self.publish(batch_id)
        return batch_id, self.current()

    def assert_export_recoverable(self, batch_id, old_pointer):
        self.assertEqual(self.current(), old_pointer)
        state = publisher.get_publication(self.conn, batch_id)
        self.assertEqual(state["publication_status"], "DB_COMMITTED")
        self.assertEqual(batch.get_batch(self.conn, batch_id)["batch_status"], "PUBLISHED")
        self.assertIsNotNone(state["error_message"])

    def test_csv_failure_preserves_pointer_and_recovers_without_redispatch(self):
        _, old_pointer = self.previous_version()
        batch_id = self.prepare([snapshot(20)])
        with patch.object(publisher, "_csv_bytes", side_effect=OSError("CSV failed")):
            with self.assertRaisesRegex(publisher.PublicationError, "CSV failed"):
                self.publish(batch_id)
        self.assert_export_recoverable(batch_id, old_pointer)
        self.assertEqual([r["movie_id"] for r in self.rows()], [30, 20])
        with patch.object(publisher, "_replace_scope", side_effect=AssertionError("recover must not write")):
            self.assertEqual(self.recover(batch_id)["publication_status"], "COMPLETE")
        self.assertEqual(json.loads(self.current())["batch_id"], batch_id)

    def test_csv_written_json_failure_preserves_pointer_and_recovers(self):
        _, old_pointer = self.previous_version()
        batch_id = self.prepare([snapshot(20)])
        written = []
        actual_write = publisher._write_file
        def fail_json(path, content):
            if path.name == "latest.json":
                raise OSError("JSON failed")
            actual_write(path, content)
            written.append(path.name)
        with patch.object(publisher, "_write_file", side_effect=fail_json):
            with self.assertRaisesRegex(publisher.PublicationError, "JSON failed"):
                self.publish(batch_id)
        self.assertEqual(written, ["latest.csv"])
        self.assertFalse(self.version(batch_id).exists())
        self.assert_export_recoverable(batch_id, old_pointer)
        self.assertEqual(self.recover(batch_id)["publication_status"], "COMPLETE")

    def test_files_complete_but_pointer_interrupt_recovers_same_bytes(self):
        _, old_pointer = self.previous_version()
        batch_id = self.prepare([snapshot(20)])
        with patch.object(publisher, "_update_current", side_effect=OSError("pointer failed")):
            with self.assertRaisesRegex(publisher.PublicationError, "pointer failed"):
                self.publish(batch_id)
        self.assert_export_recoverable(batch_id, old_pointer)
        old_files = {f.name: f.read_bytes() for f in self.version(batch_id).iterdir()}
        self.recover(batch_id)
        self.assertEqual({f.name: f.read_bytes() for f in self.version(batch_id).iterdir()}, old_files)
        self.assertEqual(json.loads(self.current())["batch_id"], batch_id)

    def test_manifest_tampering_refuses_promotion_and_preserves_prior_version(self):
        prior, old_pointer = self.previous_version()
        batch_id = self.prepare([snapshot(20)])
        with patch.object(publisher, "_update_current", side_effect=OSError("interrupted")):
            with self.assertRaises(publisher.PublicationError):
                self.publish(batch_id)
        p = self.version(batch_id) / "manifest.json"
        p.write_text("{}", encoding="utf-8")
        old_bytes = (self.version(prior) / "latest.json").read_bytes()
        with self.assertRaisesRegex(publisher.PublicationError, "hash mismatch: manifest"):
            self.recover(batch_id)
        self.assert_export_recoverable(batch_id, old_pointer)
        self.assertEqual((self.version(prior) / "latest.json").read_bytes(), old_bytes)
        self.assertEqual(p.read_text(), "{}")

    def test_pointer_done_but_complete_state_write_failed_recovers(self):
        self.previous_version()
        batch_id = self.prepare([snapshot(20)])
        self.conn.execute("""
            CREATE TRIGGER stop_complete BEFORE UPDATE ON publication_records WHEN NEW.publication_status='COMPLETE'
            BEGIN SELECT RAISE(ABORT,'complete state failed'); END
        """)
        with self.assertRaisesRegex(publisher.PublicationError, "complete state failed"):
            self.publish(batch_id)
        finished_pointer = self.current()
        self.assertEqual(json.loads(finished_pointer)["batch_id"], batch_id)
        self.assertEqual(publisher.get_publication(self.conn, batch_id)["publication_status"], "DB_COMMITTED")
        self.conn.execute("DROP TRIGGER stop_complete")
        with patch.object(publisher, "_replace_scope", side_effect=AssertionError("repeat write")), \
             patch.object(publisher, "_update_current", side_effect=AssertionError("repeat pointer")):
            self.assertEqual(self.recover(batch_id)["publication_status"], "COMPLETE")
        self.assertEqual(self.current(), finished_pointer)

    def test_old_export_recovers_its_committed_rows_without_rewinding_pointer(self):
        old = self.prepare([snapshot(20, title="Earlier published")])
        self.publish(old, export=False)
        new = self.prepare([snapshot(21, title="Later published")])
        self.publish(new)
        before = self.current()
        with patch.object(publisher, "_replace_scope", side_effect=AssertionError("repeat write")):
            self.recover(old)
        self.assertEqual(self.file_json(self.version(old) / "latest.json")[0]["title"], "Earlier published")
        self.assertEqual(self.current(), before)
        self.assertEqual([r["movie_id"] for r in self.rows()], [30, 21])


    def test_database_rollback_preserves_old_pointer_and_version(self):
        previous, pointer = self.previous_version()
        complete = {f.name: f.read_bytes() for f in self.version(previous).iterdir()}
        original_rows = self.rows()
        attempted = self.prepare([snapshot(20)])
        with patch.object(publisher, "_verify_written", side_effect=RuntimeError("rollback after writing")):
            with self.assertRaises(publisher.PublicationError):
                self.publish(attempted)
        self.assertEqual(self.rows(), original_rows)
        self.assertEqual(self.current(), pointer)
        self.assertEqual({f.name: f.read_bytes() for f in self.version(previous).iterdir()}, complete)
        self.assertFalse(self.version(attempted).exists())

    def test_nonfinite_tampered_task_evidence_fails_preflight(self):
        batch_id = self.prepare()
        with self.conn:
            self.conn.execute("UPDATE collection_batch_items SET evidence_json='1e999' WHERE batch_id=?", (batch_id,))
        self.assertIn("invalid_gate_evidence", self.validation(batch_id)["errors"])
        with self.assertRaises(publisher.PublicationError):
            self.publish(batch_id)

if __name__ == "__main__":
    unittest.main()
