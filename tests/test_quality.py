import contextlib
import csv
import hashlib
import io
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from quality.checks import EXPORT_FIELDS, run_checks
from quality.cli import JSON_REPORT, MD_REPORT, main


SNAPSHOT_DDL = """
CREATE TABLE movies_snapshot (
    id INTEGER PRIMARY KEY, movie_id INTEGER NOT NULL, snapshot_date TEXT NOT NULL,
    title TEXT, score REAL, film_type TEXT, country TEXT, release_date TEXT,
    box_office REAL, box_raw TEXT, want_count INTEGER, director TEXT, star TEXT,
    duration INTEGER, film_url TEXT, category TEXT, crawl_time TEXT,
    box_first_week REAL, yesterday_rank INTEGER, score_count INTEGER {unique}
)
"""
BOARD_DDL = """
CREATE TABLE movies_board (
    id INTEGER PRIMARY KEY, movie_id INTEGER NOT NULL, board_type TEXT NOT NULL,
    board_name TEXT, board_rank TEXT, board_metric TEXT, board_metric_value REAL,
    title TEXT, score REAL, film_type TEXT, country TEXT, release_date TEXT,
    duration INTEGER, box_office REAL, box_first_week REAL, box_raw TEXT,
    yesterday_rank INTEGER, want_count INTEGER, score_count INTEGER, director TEXT,
    star TEXT, film_url TEXT, fetch_date TEXT {unique}
)
"""
LATEST_DDL = """
CREATE VIEW movies_latest AS SELECT * FROM movies_snapshot
WHERE snapshot_date = (SELECT MAX(snapshot_date) FROM movies_snapshot)
"""
NOW = datetime(2026, 1, 20, tzinfo=timezone.utc)


class QualityTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.data = self.root / "data"
        self.data.mkdir()
        self.db = self.data / "maoyan.db"

    def fixture(self, *, snapshot_unique=True, board_unique=True, snapshot_updates=None):
        row = {
            "movie_id": 10, "title": "样例电影", "score": 8.5, "film_type": "剧情",
            "country": "中国", "release_date": "2026-01-02", "box_office": 100,
            "box_first_week": 60, "box_raw": "100", "yesterday_rank": 1,
            "want_count": 17, "score_count": 3, "director": "甲", "star": "乙",
            "duration": 90, "film_url": "https://example.invalid/films/10", "category": "hot",
        }
        snapshot = {**row, "snapshot_date": "2026-01-10", "crawl_time": "2026-01-10 08:00:00"}
        snapshot.update(snapshot_updates or {})
        board = {key: value for key, value in row.items() if key != "category"}
        board.update(board_type="classic100", board_name="经典榜", board_rank="1",
                     board_metric="score", board_metric_value=8.5, fetch_date="2026-01-10")
        # Only the disposable database is opened for writes to create fixtures.
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(SNAPSHOT_DDL.format(unique=", UNIQUE(movie_id,snapshot_date)" if snapshot_unique else ""))
            conn.execute(BOARD_DDL.format(unique=", UNIQUE(movie_id,board_type)" if board_unique else ""))
            conn.execute(LATEST_DDL)
            self.insert(conn, "movies_snapshot", snapshot)
            self.insert(conn, "movies_board", board)
        self.export([{key: snapshot[key] for key in EXPORT_FIELDS}])
        return snapshot, board

    @staticmethod
    def insert(conn, table, row):
        conn.execute(f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join('?' for _ in row)})",
                     tuple(row.values()))

    def export(self, rows, *, csv_rows=None, json_rows=None):
        with (self.data / "latest.csv").open("w", encoding="utf-8-sig", newline="") as file:
            writer = csv.DictWriter(file, fieldnames=EXPORT_FIELDS)
            writer.writeheader()
            writer.writerows(rows if csv_rows is None else csv_rows)
        (self.data / "latest.json").write_text(
            json.dumps(rows if json_rows is None else json_rows, ensure_ascii=False), encoding="utf-8",
        )

    def update(self, sql, params=()):
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(sql, params)

    def audit(self):
        return run_checks(self.data, now=NOW)

    def rule(self, report, name, source, *, fields=None):
        matches = [item for item in report["results"] if item["rule"] == name and item["source"] == source
                   and (fields is None or item["fields"] == list(fields))]
        self.assertEqual(len(matches), 1, matches)
        return matches[0]

    def invoke(self, args=()):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            status = main(args, root=self.root)
        return status, err.getvalue()

    def test_normal_database_is_read_only_and_healthy(self):
        self.fixture()
        contents_before = hashlib.sha256(self.db.read_bytes()).digest()
        connect = sqlite3.connect
        queries = []

        def trace(*args, **kwargs):
            connection = connect(*args, **kwargs)
            connection.set_trace_callback(queries.append)
            return connection

        with patch("quality.checks.sqlite3.connect", side_effect=trace) as opened:
            report = self.audit()
        uri = opened.call_args.args[0]
        self.assertTrue(uri.endswith("?mode=ro"))
        self.assertTrue(opened.call_args.kwargs["uri"])
        self.assertIn("PRAGMA query_only = ON", queries)
        self.assertEqual(self.rule(report, "db.integrity", "SQLite")["status"], "PASS")
        self.assertEqual(report["summary"]["error_count"], 0)
        self.assertEqual(report["summary"]["warning_count"], 0)
        self.assertEqual(hashlib.sha256(self.db.read_bytes()).digest(), contents_before)
        self.assertFalse(list(self.data.glob("maoyan.db-*")))

    def test_missing_database(self):
        report = self.audit()
        self.assertEqual(self.rule(report, "db.file", "SQLite")["severity"], "ERROR")
        self.assertFalse(self.db.exists())

    def test_invalid_database_integrity(self):
        self.db.write_bytes(b"not a SQLite database" * 100)
        report = self.audit()
        self.assertEqual(self.rule(report, "db.integrity", "SQLite")["severity"], "ERROR")

    def test_duplicate_snapshot_business_key(self):
        snapshot, _ = self.fixture(snapshot_unique=False)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            self.insert(conn, "movies_snapshot", snapshot)
        audit = self.audit()
        item = self.rule(audit, "data.business_key", "movies_snapshot")
        self.assertEqual((item["severity"], item["occurrences"]), ("ERROR", 1))
        self.assertEqual(item["details"][0]["excess_rows"], 1)
        self.assertEqual(self.rule(audit, "db.unique_index", "movies_snapshot")["severity"], "ERROR")

    def test_duplicate_board_business_key(self):
        _, row = self.fixture(board_unique=False)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            self.insert(conn, "movies_board", row)
        item = self.rule(self.audit(), "data.business_key", "movies_board")
        self.assertEqual(item["severity"], "ERROR")
        self.assertEqual(item["details"][0]["records"], 2)

    def test_required_fields_missing(self):
        self.fixture(snapshot_updates={"title": " ", "snapshot_date": ""})
        self.update("UPDATE movies_board SET board_type='', board_rank=NULL")
        report = self.audit()
        for source, fields in (("movies_snapshot", {"title", "snapshot_date"}),
                               ("movies_board", {"board_type", "board_rank"})):
            item = self.rule(report, "data.required", source)
            self.assertEqual(item["severity"], "ERROR")
            self.assertEqual({x["field"] for x in item["details"]}, fields)

    def test_out_of_range_rating(self):
        self.fixture(snapshot_updates={"score": 10.5})
        item = self.rule(self.audit(), "data.numeric_range", "movies_snapshot")
        self.assertEqual(item["details"][0]["field"], "score")
        self.assertEqual(item["severity"], "ERROR")

    def test_negative_box_office_and_board_metric(self):
        self.fixture(snapshot_updates={"box_office": -1})
        self.update("UPDATE movies_board SET board_metric_value=-1")
        report = self.audit()
        for s, field in (("movies_snapshot", "box_office"), ("movies_board", "board_metric_value")):
            item = self.rule(report, "data.numeric_range", s)
            self.assertEqual(item["severity"], "ERROR")
            self.assertEqual(item["details"][0]["field"], field)

    def test_bad_calendar_dates_and_date_formats(self):
        self.fixture(snapshot_updates={"snapshot_date": "2026-1-10", "release_date": "2026-02-30"})
        self.update("UPDATE movies_board SET fetch_date='2026/01/10'")
        report = self.audit()
        item = self.rule(report, "data.date_format", "movies_snapshot")
        self.assertEqual({d["field"] for d in item["details"]}, {"snapshot_date", "release_date"})
        self.assertEqual(self.rule(report, "data.date_format", "movies_board")["severity"], "ERROR")

    def test_upcoming_release_after_snapshot_is_expected(self):
        self.fixture(snapshot_updates={"category": "upcoming", "release_date": "2026-02-01"})
        report = self.audit()
        self.assertEqual(self.rule(report, "data.date_plausibility", "movies_snapshot")["status"], "PASS")
        self.assertEqual(report["metrics"]["hot_movie_count"], 0)

    def test_hot_release_after_snapshot_is_flagged(self):
        self.fixture(snapshot_updates={"release_date": "2026-02-01"})
        self.assertEqual(self.rule(self.audit(), "data.date_plausibility", "movies_snapshot")["severity"], "WARNING")

    def test_csv_and_json_row_counts_differ(self):
        snapshot, _ = self.fixture()
        exports = [{k: snapshot[k] for k in EXPORT_FIELDS}]
        self.export(exports, json_rows=[])
        item = self.rule(self.audit(), "export.row_counts", "latest exports")
        self.assertEqual(item["severity"], "ERROR")
        self.assertEqual(item["details"][0]["latest.json"], 0)

    def test_csv_sqlite_field_value_diff_has_movie_id_and_type(self):
        snapshot, _ = self.fixture()
        row = {k: snapshot[k] for k in EXPORT_FIELDS}
        self.export([row], csv_rows=[{**row, "box_office": "101"}])
        item = self.rule(self.audit(), "export.values", "latest.csv")
        self.assertEqual(item["details"], [{"movie_id": 10, "field": "box_office",
                                            "difference_type": "value_mismatch"}])

    def test_different_missing_and_extra_ids_even_when_counts_match(self):
        snapshot, _ = self.fixture()
        row = {k: snapshot[k] for k in EXPORT_FIELDS}
        self.export([row], csv_rows=[{**row, "movie_id": 99}])
        item = self.rule(self.audit(), "export.values", "latest.csv")
        self.assertEqual({d["difference_type"] for d in item["details"]}, {"missing_record", "unexpected_record"})

    def test_bad_export_schema_and_duplicate_ids(self):
        snapshot, _ = self.fixture()
        row = {k: snapshot[k] for k in EXPORT_FIELDS}
        bad = {k: v for k, v in row.items() if k != "duration"}
        self.export([row], csv_rows=[row, row], json_rows=[bad])
        report = self.audit()
        self.assertEqual(self.rule(report, "export.fields", "latest.json")["details"][0]["missing"], ["duration"])
        self.assertEqual(self.rule(report, "export.movie_id", "latest.csv")["details"][0]["excess_rows"], 1)

    def test_null_empty_string_and_zero_are_profiled_separately(self):
        self.fixture(snapshot_updates={"box_first_week": None, "release_date": "", "score": 0})
        report = self.audit()
        counts = self.rule(report, "data.field_profile", "movies_snapshot")["details"]["fields"]
        self.assertEqual(counts["box_first_week"]["null"], 1)
        self.assertEqual(counts["release_date"]["empty_string"], 1)
        self.assertEqual(counts["score"]["numeric_zero"], 1)
        for f in ("latest.csv", "latest.json"):
            self.assertEqual(self.rule(report, "export.values", f)["status"], "PASS")

    def test_json_empty_string_is_not_sql_null(self):
        snapshot, _ = self.fixture(snapshot_updates={"box_first_week": None})
        row = {k: snapshot[k] for k in EXPORT_FIELDS}
        self.export([row], json_rows=[{**row, "box_first_week": ""}])
        report = self.audit()
        self.assertEqual(self.rule(report, "export.values", "latest.csv")["status"], "PASS")
        self.assertEqual(self.rule(report, "export.values", "latest.json")["details"][0]["difference_type"],
                         "null_mismatch")

    def test_zero_rating_is_warning(self):
        self.fixture(snapshot_updates={"score": 0})
        item = self.rule(self.audit(), "snapshot.zero_needs_review", "movies_snapshot", fields=("score",))
        self.assertEqual((item["severity"], item["occurrences"]), ("WARNING", 1))

    def test_first_week_above_total_is_warning(self):
        self.fixture(snapshot_updates={"box_first_week": 120})
        item = self.rule(self.audit(), "snapshot.first_week_above_total", "movies_snapshot")
        self.assertEqual(item["severity"], "WARNING")

    def test_cross_board_film_is_not_a_duplicate(self):
        _, row = self.fixture()
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            self.insert(conn, "movies_board", {**row, "board_type": "na_box",
                        "board_metric": "box_weekly", "board_metric_value": 100})
        report = self.audit()
        self.assertEqual(self.rule(report, "data.business_key", "movies_board")["status"], "PASS")
        self.assertEqual(report["metrics"]["board_rows"], 2)
        self.assertEqual(report["metrics"]["distinct_board_movies"], 1)
        self.assertEqual(report["metrics"]["cross_board_movies"], 1)
        coverage = self.rule(report, "board.coverage", "movies_board")["details"]["by_board"]
        self.assertIn("万美元", {m["unit"] for group in coverage for m in group["metric_kinds"]})

    def test_latest_view_cannot_omit_a_valid_row(self):
        self.fixture()
        self.update("DROP VIEW movies_latest")
        self.update("CREATE VIEW movies_latest AS SELECT * FROM movies_snapshot WHERE 0")
        item = self.rule(self.audit(), "db.latest_view", "movies_latest")
        self.assertEqual(item["severity"], "ERROR")

    def test_future_volume_changes_use_actual_latest_view(self):
        row, _ = self.fixture()
        newer = {**row, "snapshot_date": "2026-01-11"}
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            for movie_id in (11, 12, 13):
                self.insert(conn, "movies_snapshot", {**newer, "movie_id": movie_id})
        self.export([{k: (movie_id if k == "movie_id" else row[k]) for k in EXPORT_FIELDS}
                     for movie_id in (11, 12, 13)])
        report = self.audit()
        self.assertEqual(report["metrics"]["latest_rows"], 3)
        self.assertEqual(report["metrics"]["snapshot_date"], "2026-01-11")
        self.assertEqual(report["summary"]["error_count"], 0)

    def test_report_json_structure_and_cli_warning_exit_codes(self):
        self.fixture(snapshot_updates={"score": 0})
        self.assertEqual(self.invoke()[0], 0)
        directory = self.root / "reports"
        report = json.loads((directory / JSON_REPORT).read_text(encoding="utf-8"))
        self.assertEqual(report["schema_version"], 1)
        self.assertEqual(report["acceptance"], {"strict": False, "passed": True})
        self.assertEqual(report["summary"]["total_rules"], len(report["results"]))
        self.assertEqual(report["summary"]["warning_count"], 1)
        self.assertIn("snapshot.zero_needs_review", (directory / MD_REPORT).read_text(encoding="utf-8"))
        self.assertEqual(self.invoke(("--strict",))[0], 1)
        report = json.loads((directory / JSON_REPORT).read_text(encoding="utf-8"))
        self.assertEqual(report["acceptance"], {"strict": True, "passed": False})

    def test_cli_returns_failure_for_errors(self):
        self.fixture(snapshot_updates={"score": 11})
        self.assertEqual(self.invoke()[0], 1)

    def test_report_write_failure_is_explicit(self):
        self.fixture()
        (self.root / "reports").write_text("blocking file", encoding="utf-8")
        code, error = self.invoke()
        self.assertEqual(code, 1)
        self.assertIn("质量报告生成失败", error)


if __name__ == "__main__":
    unittest.main()
