import importlib
import sqlite3
import sys
import tempfile
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch


PROTECTED = (
    "id", "movie_id", "board_type", "board_name", "board_rank",
    "board_metric", "board_metric_value", "fetch_date",
)
OBSERVATIONS = ("box_office", "box_first_week", "box_raw", "yesterday_rank", "want_count")


class BoardProtectionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sandbox = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        cls.addClassCleanup(sandbox.cleanup)
        scratch = Path(sandbox.name)
        # Keep even import-time cache setup inside a disposable directory.
        config = types.ModuleType("config")
        config.DATA_DIR = scratch
        config.CACHE_DIR = scratch / "cache"
        config.WORKERS = 2
        config.DB_CONFIG = {}
        spider = types.ModuleType("spider")
        spider.fetch = Mock(side_effect=AssertionError("The test must not fetch"))
        spider.get_detail = Mock(side_effect=AssertionError("The test must stub details"))
        spider.set_interval = Mock()
        with patch.dict(sys.modules, config=config, spider=spider):
            sys.modules.pop("storage", None)
            sys.modules.pop("board", None)
            cls.storage = importlib.import_module("storage")
            cls.board = importlib.import_module("board")

    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / "maoyan.db"
        self.conn = sqlite3.connect(self.db)
        self.addCleanup(self.conn.close)
        self.conn.row_factory = sqlite3.Row
        self.cards = [
            {
                "movie_id": 10, "board_type": "daily_box", "board_name": "Daily",
                "board_rank": "3", "board_metric": "box_daily", "board_metric_value": 100,
                "fetch_date": "2026-11-11", "title": "Film A", "score": 8.1, "score_count": 42,
                "director": None, "star": "Original A", "film_type": "", "country": " ",
                "box_office": 12000, "box_first_week": 7000, "box_raw": "12000",
                "yesterday_rank": 4, "want_count": 75,
            },
            {
                "movie_id": 10, "board_type": "want_all", "board_name": "Want",
                "board_rank": "8", "board_metric": "want", "board_metric_value": 200,
                "fetch_date": "2026-11-10", "title": "Film A on Want", "score": 0,
                "score_count": 0, "director": " ", "star": "Original B", "film_type": "",
            },
            {
                "movie_id": 11, "board_type": "daily_box", "board_name": "Daily",
                "board_rank": "4", "board_metric": "box_daily", "board_metric_value": 95,
                "fetch_date": "2026-11-11", "title": "Film B", "director": "Other director",
            },
        ]
        self.conn.execute(self.storage.BOARD_DDL_SQLITE)
        # Seed directly so test fixtures can distinguish whitespace and NULL.
        for row in self.cards:
            columns = ", ".join(row)
            placeholders = ", ".join("?" for _ in row)
            self.conn.execute(f"INSERT INTO movies_board ({columns}) VALUES ({placeholders})",
                              tuple(row.values()))
        self.conn.commit()

    def rows(self, movie_id=None):
        if movie_id is None:
            return [dict(r) for r in self.conn.execute("SELECT * FROM movies_board ORDER BY id")]
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM movies_board WHERE movie_id=? ORDER BY id", (movie_id,))]

    def update(self, details, movie_id=10, **metadata):
        return self.storage.update_movie_details(self.conn, movie_id, details, **metadata)

    @staticmethod
    def project(rows, fields):
        return [{f: row.get(f) for f in fields} for row in rows]

    def test_normal_detail_update(self):
        result = self.update({"director": "Director", "film_type": "Drama"}, source="fixture")
        self.assertEqual((result["matched_rows"], result["updated_rows"]), (2, 2))
        self.assertEqual(result["updated_fields"], ["director", "film_type"])
        self.assertEqual(result["source"], "fixture")
        self.assertEqual([(r["director"], r["film_type"]) for r in self.rows(10)],
                         [("Director", "Drama"), ("Director", "Drama")])

    def test_board_ranks_remain_3_and_8(self):
        self.update({"director": "Director", "board_rank": "1"})
        self.assertEqual([r["board_rank"] for r in self.rows(10)], ["3", "8"])

    def test_board_metric_labels_and_values_remain_independent(self):
        self.update({"board_metric": "score", "board_metric_value": 999, "director": "Director"})
        self.assertEqual([(r["board_metric"], r["board_metric_value"]) for r in self.rows(10)],
                         [("box_daily", 100), ("want", 200)])

    def test_board_types_and_names_remain_unchanged(self):
        self.update({"board_type": "classic100", "board_name": "Injected", "score": 9})
        self.assertEqual([(r["board_type"], r["board_name"]) for r in self.rows(10)],
                         [("daily_box", "Daily"), ("want_all", "Want")])

    def test_cross_board_cards_keep_all_protected_fields(self):
        before = self.project(self.rows(10), PROTECTED)
        self.assertEqual(len(before), 2)
        self.update({"board_rank": "2", "board_type": "other", "fetch_date": "2026-12-01",
                     "board_metric_value": 123, "director": "Director", "score": 9})
        self.assertEqual(self.project(self.rows(10), PROTECTED), before)

    def test_detail_update_preserves_both_row_identities(self):
        before = [r["id"] for r in self.rows(10)]
        self.update({"star": "New star", "film_type": "Drama"})
        self.assertEqual([r["id"] for r in self.rows(10)], before)
        self.assertEqual(len(self.rows()), 3)

    def test_other_movie_is_untouched(self):
        before = self.rows(11)
        self.update({"director": "For A", "score": 9})
        self.assertEqual(self.rows(11), before)

    def test_null_does_not_erase_existing_detail(self):
        result = self.update({"star": None})
        self.assertEqual([r["star"] for r in self.rows(10)], ["Original A", "Original B"])
        self.assertEqual(result["records"][0]["skipped_fields"]["star"], "null_value")

    def test_empty_string_does_not_erase_existing_detail(self):
        result = self.update({"star": ""})
        self.assertEqual([r["star"] for r in self.rows(10)], ["Original A", "Original B"])
        self.assertEqual(result["records"][1]["skipped_fields"]["star"], "empty_string")

    def test_whitespace_does_not_erase_existing_detail(self):
        result = self.update({"star": " \t\n "})
        self.assertEqual([r["star"] for r in self.rows(10)], ["Original A", "Original B"])
        self.assertEqual(result["records"][0]["skipped_fields"]["star"], "whitespace_only")

    def test_valid_values_fill_null_blanks_and_score_placeholders(self):
        result = self.update({"director": " Director ", "country": "CN", "duration": 111,
                              "release_date": "2026-02-30", "score": 9, "score_count": 500})
        daily, want = self.rows(10)
        self.assertEqual([r["director"] for r in (daily, want)], ["Director", "Director"])
        self.assertEqual([r["country"] for r in (daily, want)], ["CN", "CN"])
        self.assertEqual([r["duration"] for r in (daily, want)], [111, 111])
        self.assertEqual((daily["score"], daily["score_count"]), (8.1, 42))
        self.assertEqual((want["score"], want["score_count"]), (9, 500))
        self.assertEqual(result["records"][0]["skipped_fields"]["release_date"], "invalid_date")

    def test_non_allowlisted_fields_cannot_change(self):
        before = self.project(self.rows(), (*PROTECTED, *OBSERVATIONS))
        result = self.update({"want_count": 99, "box_office": 55, "batch_id": "ignored",
                              "film_type = 'inject' --": "bad", "director": "Director"})
        self.assertEqual(self.project(self.rows(), (*PROTECTED, *OBSERVATIONS)), before)
        skipped = result["records"][0]["skipped_fields"]
        self.assertEqual(skipped["film_type = 'inject' --"], "not_in_detail_allowlist")
        self.assertEqual(skipped["batch_id"], "not_in_detail_allowlist")

    def test_primary_and_movie_ids_are_read_only(self):
        before = self.project(self.rows(), PROTECTED)
        report = self.update({"id": 99, "movie_id": 10, "director": "Director"})
        self.assertEqual(report["records"][0]["skipped_fields"]["id"], "not_in_detail_allowlist")
        mismatch = self.update({"id": 99, "movie_id": 11, "film_type": "Should not cross"})
        self.assertEqual(mismatch["updated_rows"], 0)
        self.assertEqual(mismatch["records"][0]["skipped_fields"]["film_type"], "movie_id_mismatch")
        self.assertEqual(self.project(self.rows(), PROTECTED), before)

    def test_unknown_movie_never_creates_cards(self):
        before = self.rows()
        result = self.update({"director": "Unknown"}, movie_id=999)
        self.assertEqual((result["matched_rows"], result["updated_rows"]), (0, 0))
        self.assertEqual(result["skipped_fields"], {"director": "movie_not_found"})
        self.assertEqual(self.rows(), before)

    def test_parameterized_values_and_movie_filter(self):
        text = "Director'); DROP TABLE movies_board; --"
        self.update({"director": text})
        self.assertEqual([r["director"] for r in self.rows(10)], [text, text])
        before = self.rows()
        with self.assertRaises(ValueError):
            self.update({"director": "Invalid"}, movie_id="10 OR 1=1")
        self.assertEqual(self.rows(), before)

    def test_batch_enrichment_through_crawl_and_storage_preserves_all_cards(self):
        def detail(movie_id):
            if movie_id == 10:
                return {"movie_id": 10, "director": "A director", "board_rank": "99",
                        "board_type": "other", "board_metric_value": 999, "fetch_date": "2030-01-01"}
            return {"movie_id": 11, "film_type": "Drama B"}

        protected = PROTECTED[1:]
        for fetch_detail in (detail, lambda _: None):
            with self.subTest(detail_available=fetch_detail is detail):
                with patch.object(self.board, "fetch_all_boards", return_value=self.cards), \
                     patch.object(self.board, "get_detail", side_effect=fetch_detail) as requests:
                    rows = self.board.crawl_boards(workers=1)
                self.assertEqual(sorted(c.args[0] for c in requests.call_args_list), [10, 11])
                self.assertEqual(self.project(rows, protected), self.project(self.cards, protected))
                self.assertIsNone(self.cards[0]["director"])
                if fetch_detail is detail:
                    self.assertEqual([row["director"] for row in rows],
                                     ["A director", "A director", "Other director"])
                    self.assertEqual(rows[2]["film_type"], "Drama B")
                with patch.object(self.storage, "DATA_DIR", self.root):
                    self.assertEqual(self.storage.save_boards(rows, backend="sqlite"), 3)
                by_key = lambda cards: {(r["movie_id"], r["board_type"]): r for r in cards}
                self.assertEqual(by_key(self.project(self.rows(), protected)),
                                 by_key(self.project(self.cards, protected)))

    def test_rollback_preserves_all_cards_and_caller_transaction(self):
        self.conn.executescript("""
            CREATE TRIGGER reject_want_detail BEFORE UPDATE OF director ON movies_board
            WHEN NEW.board_type = 'want_all'
            BEGIN SELECT RAISE(ABORT, 'injected detail failure'); END;
        """)
        before = self.rows()
        self.conn.execute("BEGIN")
        self.conn.execute("UPDATE movies_board SET director='Outer edit' WHERE movie_id=11")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "injected detail failure"):
            self.update({"director": "Both cards"})
        self.assertEqual(self.rows(10), before[:2])
        self.assertEqual(self.rows(11)[0]["director"], "Outer edit")
        self.assertTrue(self.conn.in_transaction)
        self.conn.rollback()
        self.assertEqual(self.rows(), before)

    def test_one_detail_update_is_idempotent_when_repeated(self):
        details = {"director": "Director", "score": 9}
        self.assertEqual(self.update(details)["updated_rows"], 2)
        before = self.rows()
        repeat = self.update(details)
        self.assertEqual(repeat["updated_rows"], 0)
        self.assertEqual(repeat["records"][0]["skipped_fields"]["director"], "already_current")
        self.assertEqual(self.rows(), before)

    def test_original_unique_key_is_enforced_after_update(self):
        self.update({"director": "Director"})
        with self.assertRaises(sqlite3.IntegrityError), self.conn:
            self.conn.execute("INSERT INTO movies_board(movie_id,board_type) VALUES(?,?)", (10, "daily_box"))
        indexes = self.conn.execute("PRAGMA index_list(movies_board)").fetchall()
        self.assertEqual(len(indexes), 1)
        self.assertEqual(indexes[0]["unique"], 1)
        columns = self.conn.execute("SELECT name FROM pragma_index_info(?) ORDER BY seqno",
                                    (indexes[0]["name"],)).fetchall()
        self.assertEqual([row["name"] for row in columns], ["movie_id", "board_type"])

    def test_verified_score_refresh_requires_newer_evidence_and_preserves_business_fields(self):
        before = self.rows()
        values = {"score": 9.3, "score_count": 100}
        def at(day):
            return datetime(2026, 11, day, 12, tzinfo=timezone.utc)
        stale = self.update(values, source="fixture", observed_at=at(9))
        self.assertEqual(stale["updated_rows"], 0)
        newer = self.update(values, source="verified detail", observed_at=at(13),
                            verified_baselines={"daily_box": (at(12), {"score": 8.1, "score_count": 41})})
        self.assertEqual(newer["records"][0]["updated_fields"], ["score"])
        self.assertEqual(newer["records"][0]["skipped_fields"]["score_count"], "baseline_value_mismatch")
        older = self.update({"score": 9.8}, source="verified detail", observed_at=at(12),
                            verified_baselines={"daily_box": (at(13), {"score": 9.3})})
        self.assertEqual(older["updated_rows"], 0)
        self.assertEqual(older["records"][0]["skipped_fields"]["score"], "not_newer_than_verified_observation")
        after = self.rows()
        unchanged = tuple(k for k in after[0] if k not in ("score", "score_count"))
        self.assertEqual(self.project(after, unchanged), self.project(before, unchanged))


if __name__ == "__main__":
    unittest.main()
