"""Read-only quality rules for the portfolio SQLite database and its latest exports."""

import csv
import json
import math
import re
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path


EXPORT_FIELDS = (
    "movie_id", "title", "score", "film_type", "country", "release_date",
    "box_office", "box_first_week", "box_raw", "yesterday_rank", "want_count",
    "score_count", "director", "star", "duration", "film_url", "category",
)
INTEGER_FIELDS = {"movie_id", "yesterday_rank", "want_count", "score_count", "duration"}
REAL_FIELDS = {"score", "box_office", "box_first_week", "board_metric_value"}
NULLABLE_EXPORT_NUMBERS = {"box_office", "box_first_week", "yesterday_rank"}
# A CSV cell cannot distinguish NULL from an empty string for these fields.
NULLABLE_CSV_FIELDS = NULLABLE_EXPORT_NUMBERS | {"release_date"}
SNAPSHOT = "movies_snapshot"
BOARD = "movies_board"
LATEST = "movies_latest"

SNAPSHOT_FIELDS = ("id", "snapshot_date", "crawl_time", *EXPORT_FIELDS)
BOARD_FIELDS = (
    "id", "movie_id", "board_type", "board_name", "board_rank", "board_metric",
    "board_metric_value", "title", "score", "film_type", "country", "release_date",
    "duration", "box_office", "box_first_week", "box_raw", "yesterday_rank",
    "want_count", "score_count", "director", "star", "film_url", "fetch_date",
)
SCHEMA = {SNAPSHOT: SNAPSHOT_FIELDS, BOARD: BOARD_FIELDS, LATEST: SNAPSHOT_FIELDS}
KEYS = {SNAPSHOT: ("movie_id", "snapshot_date"), BOARD: ("movie_id", "board_type")}
REQUIRED = {
    SNAPSHOT: (*KEYS[SNAPSHOT], "title"),
    BOARD: (*KEYS[BOARD], "title", "board_rank", "board_metric", "board_metric_value", "fetch_date"),
}
SNAPSHOT_METRICS = ("score", "score_count", "box_office", "box_first_week", "want_count", "duration")
BOARD_DETAILS = (
    "score", "release_date", "film_type", "country", "duration", "box_office",
    "box_first_week", "director", "star",
)
METRIC_UNITS = {"score": "分", "want": "人", "box_daily": "人民币万元", "box_weekly": "万美元"}
ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\Z")


class Audit:
    def __init__(self, db_path, now):
        self.checked_at = now.isoformat(timespec="seconds")
        self.database_path = str(db_path)
        self.metrics = {
            "snapshot_date": None, "snapshot_rows": None, "latest_rows": None,
            "hot_movie_count": None, "board_rows": None, "distinct_board_movies": None,
            "board_type_count": None, "cross_board_movies": None,
        }
        self.results = []

    def record(self, rule, source, fields, message, *, severity="INFO", count=0,
               details=None, advice=None, status=None):
        self.results.append({
            "rule": rule, "source": source, "fields": list(fields),
            "severity": severity, "status": status or ("PASS" if severity == "INFO" else severity),
            "message": message, "occurrences": count, "details": _report_value(details), "advice": advice,
        })

    def check(self, rule, source, fields, issues, description, advice, *, severity="ERROR"):
        message = f"{description}。发现 {len(issues)} 项。" if issues else f"{description}。通过。"
        self.record(
            rule, source, fields, message, severity=severity if issues else "INFO",
            count=len(issues), details=issues or None, advice=advice,
        )

    def report(self):
        severity = Counter(r["severity"] for r in self.results)
        status = Counter(r["status"] for r in self.results)
        return {
            "schema_version": 1, "checked_at": self.checked_at, "database_path": self.database_path,
            "metrics": self.metrics,
            "summary": {
                "total_rules": len(self.results), "passed_rules": status["PASS"],
                "skipped_rules": status["SKIP"], "error_count": severity["ERROR"],
                "warning_count": severity["WARNING"], "info_count": severity["INFO"],
            },
            "results": self.results,
        }


def _report_value(value):
    if isinstance(value, dict):
        return {key: _report_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_report_value(item) for item in value]
    if isinstance(value, bytes):
        return {"storage_type": "BLOB", "size": len(value)}
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    return value


def _blank(value):
    return isinstance(value, str) and not value.strip()


def _missing(value):
    return value is None or _blank(value)


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _date(value):
    if isinstance(value, str) and ISO_DATE.fullmatch(value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    return None


def _identity(row):
    return {key: row[key] for key in ("id", "movie_id", "snapshot_date", "board_type", "fetch_date")
            if key in row}


def _expected_type(field):
    if field == "id" or field in INTEGER_FIELDS:
        return "INTEGER"
    return "REAL" if field in REAL_FIELDS else "TEXT"


def _structure(conn, audit, table, objects):
    expected_kind = "view" if table == LATEST else "table"
    actual_kind = objects.get(table)
    audit.check(
        "db.object", table, (), [] if actual_kind == expected_kind else [
            {"expected": expected_kind, "actual": actual_kind}
        ], "检查数据库对象及类型", "恢复预期的 SQLite 表或视图。",
    )
    if actual_kind != expected_kind:
        return False

    cols = {row["name"]: row for row in conn.execute(f"PRAGMA table_info({table})")}
    issues = [
        {"field": field, "expected": _expected_type(field),
         "actual": cols[field]["type"] if field in cols else None}
        for field in SCHEMA[table]
        if field not in cols or cols[field]["type"].upper() != _expected_type(field)
    ]
    audit.check("db.columns", table, SCHEMA[table], issues, "检查预期列及声明类型",
                "核对 SQLite 迁移和导出契约。")
    if table in KEYS:
        pk = [row["name"] for row in sorted(cols.values(), key=lambda x: x["pk"]) if row["pk"]]
        audit.check("db.primary_key", table, ("id",), [] if pk == ["id"] else [{"actual": pk}],
                    "检查 id 单列主键", "恢复 SQLite 主键约束。")
        indexes = []
        for index in conn.execute(f"PRAGMA index_list({table})"):
            if index["unique"] and not index["partial"]:
                rows = conn.execute("SELECT name FROM pragma_index_info(?) ORDER BY seqno", (index["name"],))
                indexes.append(tuple(row["name"] for row in rows))
        key = KEYS[table]
        # Column order within a unique key does not change the uniqueness guarantee.
        index_found = any(len(idx) == len(key) and set(idx) == set(key) for idx in indexes)
        issues = [] if index_found else [{"unique_indexes": indexes}]
        issues.extend({"field": field, "reason": "missing_not_null"} for field in key
                      if field not in cols or not cols[field]["notnull"])
        audit.check("db.unique_index", table, key, issues, "检查覆盖所有记录的业务唯一约束及键非空声明",
                    "先核对与修复键值，再恢复非部分唯一索引和非空约束。")
    return all(field in cols for field in SCHEMA[table])


def _read_database(db_path, audit):
    available = db_path.is_file()
    audit.check("db.file", "SQLite", (), [] if available else [{"path": str(db_path)}],
                "检查 SQLite 文件存在", "确认数据库路径和文件可读性。")
    if not available:
        return {}

    try:
        with closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON")
            enabled = conn.execute("PRAGMA query_only").fetchone()[0]
            audit.check("db.read_only", "SQLite", (), [] if enabled == 1 else [{"query_only": enabled}],
                        "使用 mode=ro 并检查 query_only=1", "恢复只读连接保护。")
            if enabled != 1:
                return {}
            conn.execute("BEGIN")  # All SELECTs share a consistent read transaction.
            try:
                integrity = [row[0] for row in conn.execute("PRAGMA integrity_check")]
            except sqlite3.Error as exc:
                integrity = [str(exc)]
            audit.check("db.integrity", "SQLite", (), [] if integrity == ["ok"] else [{"result": integrity}],
                        "检查 SQLite integrity_check", "停止发布并核对备份与数据库文件。")
            if integrity != ["ok"]:
                return {}

            objects = dict(conn.execute("SELECT name, type FROM sqlite_master"))
            tables = {}
            for table, fields in SCHEMA.items():
                if _structure(conn, audit, table, objects):
                    cols = ", ".join(fields)
                    tables[table] = [dict(row) for row in conn.execute(f"SELECT {cols} FROM {table}")]
            return tables
    except (sqlite3.Error, OSError) as exc:
        audit.check("db.read_failure", "SQLite", (), [{"reason": str(exc)}],
                    "读取 SQLite 失败", "核对文件格式、权限和对象定义。")
        return {}


def _profile(audit, table, rows, fields):
    counts = {}
    for field in fields:
        values = [row[field] for row in rows]
        counts[field] = {
            "null": sum(v is None for v in values),
            "empty_string": values.count(""),
            "whitespace_string": sum(_blank(v) and v != "" for v in values),
            "numeric_zero": sum(_number(v) and v == 0 for v in values),
            "required_missing": sum(_missing(v) for v in values) if field in REQUIRED[table] else None,
        }
    audit.record("data.field_profile", table, fields, "分开统计 NULL、空串、纯空白、数值零和必填缺失。",
                 details={"rows": len(rows), "fields": counts})


def _duplicate_keys(rows, key):
    counts = Counter(tuple(row[f] for f in key) for row in rows)
    return [{**dict(zip(key, values)), "records": count, "excess_rows": count - 1}
            for values, count in counts.items() if count > 1]


def _required_and_unique(audit, table, rows):
    fields = REQUIRED[table]
    missing = [{"field": f, **_identity(r)} for r in rows for f in fields if _missing(r[f])]
    audit.check("data.required", table, fields, missing, "检查必填项",
                "回查源记录；缺失关键值的行交由人工处理。")
    duplicates = _duplicate_keys(rows, KEYS[table])
    audit.check("data.business_key", table, KEYS[table], duplicates, "检查重复业务键；每项为一个重复组",
                "核对写入粒度并保留重复行证据。")
    bad_ids = [_identity(r) for r in rows if not _missing(r["movie_id"])
               and (type(r["movie_id"]) is not int or r["movie_id"] <= 0)]
    audit.check("data.movie_id", table, ("movie_id",), bad_ids, "检查电影 ID 为正整数",
                "核对源影片标识与导入映射。")


def _metrics(audit, table, rows, fields):
    issues = []
    for field in fields:
        for row in rows:
            value = row[field]
            if _missing(value):
                continue
            if (not _number(value) or value < 0 or (field == "score" and value > 10)
                    or (field in INTEGER_FIELDS and type(value) is not int)):
                issues.append({"field": field, **_identity(row)})
    audit.check("data.numeric_range", table, fields, issues, "检查有限数值、非负范围及评分上限",
                "核对原始单位和解析类型，禁止用零掩盖无效值。")


def _dates(audit, table, rows, as_of):
    observed = "snapshot_date" if table == SNAPSHOT else "fetch_date"
    fields = (observed, "release_date")
    invalid = [{"field": f, **_identity(r)} for r in rows for f in fields
               if not _missing(r[f]) and _date(r[f]) is None]
    audit.check("data.date_format", table, fields, invalid, "检查 YYYY-MM-DD 和实际日历日期",
                "回查源数据并统一日期格式。")
    missing_release = [_identity(r) for r in rows if _missing(r["release_date"])]
    audit.check("data.release_date_missing", table, ("release_date",), missing_release, "检查上映日期缺失",
                "保留缺失状态，补录后再用于上映时长分析。", severity="WARNING")
    unexpected = []
    for row in rows:
        observed_date = _date(row[observed])
        release_date = _date(row["release_date"])
        if observed_date and observed_date > as_of:
            unexpected.append({"field": observed, "reason": "future_observation", **_identity(row)})
        if (table == SNAPSHOT and row["category"] == "hot"
                and release_date and observed_date and release_date > observed_date):
            unexpected.append({"field": "release_date", "reason": "hot_before_release", **_identity(row)})
    audit.check("data.date_plausibility", table, fields, unexpected, "检查未来采集日及热映早于上映的记录",
                "核对时区、分类和上映地区；待上映记录允许未来上映日期。", severity="WARNING")


def _snapshot_rules(audit, rows, as_of):
    audit.metrics["snapshot_rows"] = len(rows)
    _required_and_unique(audit, SNAPSHOT, rows)
    fields = (*REQUIRED[SNAPSHOT], *SNAPSHOT_METRICS, "release_date")
    _profile(audit, SNAPSHOT, rows, fields)
    _metrics(audit, SNAPSHOT, rows, SNAPSHOT_METRICS)
    _dates(audit, SNAPSHOT, rows, as_of)

    for field in SNAPSHOT_METRICS:
        absent = [_identity(r) for r in rows if _missing(r[field])]
        audit.check("snapshot.metric_missing", SNAPSHOT, (field,), absent, f"检查 {field} 缺失",
                    "保留缺失状态并核对原始详情；下游指标应注明有效分母。", severity="WARNING")
    for field in ("score", "duration"):
        zero = [_identity(r) for r in rows if _number(r[field]) and r[field] == 0]
        audit.check("snapshot.zero_needs_review", SNAPSHOT, (field,), zero, f"检查 {field} 数值零",
                    "核对零值是有效观察值还是缺失占位。", severity="WARNING")
    excess = [_identity(r) for r in rows if _number(r["box_office"]) and _number(r["box_first_week"])
              and 0 <= r["box_office"] < r["box_first_week"]]
    audit.check("snapshot.first_week_above_total", SNAPSHOT, ("box_first_week", "box_office"), excess,
                "比较首周票房与累计票房", "核对货币单位、快照时点及平台口径。", severity="WARNING")


def _detail_available(row, field):
    value = row[field]
    if field in {"score", "duration", "box_office", "box_first_week"}:
        return _number(value) and (0 < value <= 10 if field == "score"
                                   else value > 0 if field == "duration" else value >= 0)
    if field == "release_date":
        return _date(value) is not None
    return isinstance(value, str) and not _blank(value)


def _board_rules(audit, rows, as_of):
    _required_and_unique(audit, BOARD, rows)
    fields = (*REQUIRED[BOARD], *BOARD_DETAILS, "box_raw", "yesterday_rank", "want_count", "score_count")
    _profile(audit, BOARD, rows, fields)
    _metrics(audit, BOARD, rows, ("board_metric_value", "score"))
    _dates(audit, BOARD, rows, as_of)
    groups = defaultdict(list)
    memberships = defaultdict(set)
    for row in rows:
        groups[row["board_type"]].append(row)
        if type(row["movie_id"]) is int and row["movie_id"] > 0 and not _missing(row["board_type"]):
            memberships[row["movie_id"]].add(row["board_type"])
    cross = sum(len(boards) > 1 for boards in memberships.values())
    audit.metrics.update(board_rows=len(rows), distinct_board_movies=len({r["movie_id"] for r in rows
                         if type(r["movie_id"]) is int and r["movie_id"] > 0}),
                         board_type_count=sum(not _missing(g) for g in groups), cross_board_movies=cross)

    summary = []
    for board, group in groups.items():
        missing = {f: sum(not _detail_available(row, f) for row in group) for f in BOARD_DETAILS}
        metric_ok = sum(not _missing(r["board_metric"]) and _number(r["board_metric_value"])
                        and r["board_metric_value"] >= 0 for r in group)
        metrics = Counter(row["board_metric"] for row in group)
        summary.append({
            "board_type": board, "records": len(group),
            "distinct_movies": len({r["movie_id"] for r in group
                                    if type(r["movie_id"]) is int and r["movie_id"] > 0}),
            "valid_scores": len(group) - missing["score"],
            "detail_missing_by_field": missing,
            "detail_completeness": 1 - sum(missing.values()) / (len(group) * len(BOARD_DETAILS)),
            "metric_completeness": metric_ok / len(group),
            "duplicate_key_groups": len(_duplicate_keys(group, KEYS[BOARD])),
            "metric_kinds": [{"metric": name, "unit": METRIC_UNITS.get(name), "records": count}
                             for name, count in metrics.items()],
        })
    audit.record("board.coverage", BOARD, (*BOARD_DETAILS, "board_metric", "board_metric_value"),
                 "统计各榜记录、影片、详情和指标覆盖率。跨榜影片保留各榜记录。",
                 details={"by_board": summary, "cross_board_movies": cross})
    incomplete = [{"board_type": g["board_type"], "fields": {f: n for f, n in
                   g["detail_missing_by_field"].items() if n}}
                  for g in summary if g["detail_completeness"] < 1]
    audit.check("board.optional_details", BOARD, BOARD_DETAILS, incomplete,
                "检查详情字段覆盖；每项为一个详情不完整的榜单",
                "按榜单用途补充详情；允许卡片数据缺少详情，不将占位值纳入有效评分。", severity="WARNING")


def _latest_rules(audit, tables):
    latest, snapshots = tables.get(LATEST), tables.get(SNAPSHOT)
    if latest is None:
        return
    dates = sorted({r["snapshot_date"] for r in latest if _date(r["snapshot_date"])})
    audit.metrics.update(
        latest_rows=len(latest), snapshot_date=dates[-1] if dates else None,
        hot_movie_count=len({r["movie_id"] for r in latest if r["category"] == "hot"
                             and type(r["movie_id"]) is int and r["movie_id"] > 0}),
    )
    if snapshots is None:
        audit.record("db.latest_view", LATEST, ("snapshot_date",), "缺少可用快照表，跳过视图核对。", status="SKIP")
        return
    snapshot_dates = [r["snapshot_date"] for r in snapshots if _date(r["snapshot_date"])]
    last = max(snapshot_dates, default=None)
    expected = [r for r in snapshots if last is not None and r["snapshot_date"] == last]
    rowset = lambda rows: Counter(tuple(row[f] for f in SNAPSHOT_FIELDS) for row in rows)
    issues = [] if rowset(expected) == rowset(latest) else [
        {"expected_date": last, "expected_rows": len(expected), "actual_rows": len(latest)}
    ]
    audit.check("db.latest_view", LATEST, ("snapshot_date",), issues, "检查视图完整对应最新合法快照日",
                "核对视图定义、日期有效性和最新批次。")


def _json_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("JSON 对象含重复的字段名")
    return result


def _reject_constant(value):
    raise ValueError(f"JSON 不允许非有限数值 {value}")


def _read_export(audit, path):
    available = path.is_file()
    audit.check("export.file", path.name, (), [] if available else [{"path": str(path)}],
                "检查导出文件存在", "核对导出路径和文件是否成功落盘。")
    if not available:
        return None
    expected = set(EXPORT_FIELDS)
    issues = []
    try:
        with path.open(encoding="utf-8-sig", newline="") as file:
            if path.suffix == ".csv":
                reader = csv.DictReader(file, strict=True)
                header = reader.fieldnames or []
                if set(header) != expected or len(header) != len(expected):
                    issues.append({"record": "header", "missing": sorted(expected - set(header)),
                                   "unexpected": sorted(set(header) - expected),
                                   "duplicate_fields": sorted(k for k, n in Counter(header).items() if n > 1)})
                rows = list(reader)
            else:
                rows = json.load(file, parse_float=Decimal, parse_constant=_reject_constant,
                                 object_pairs_hook=_json_object)
                if not isinstance(rows, list):
                    raise ValueError("导出 JSON 顶层必须是数组")
    except (OSError, ValueError, InvalidOperation, csv.Error) as exc:
        audit.check("export.parse", path.name, (), [{"reason": str(exc)}], "解析导出文件",
                    "检查编码、CSV 行格式或 JSON 结构。")
        return None

    valid = []
    for index, row in enumerate(rows, 1):
        if isinstance(row, dict):
            fields = set(row)
            absent_cells = sorted(k for k in fields & expected if path.suffix == ".csv" and row[k] is None)
            if fields == expected and not absent_cells:
                valid.append(row)
                continue
            issues.append({"record": index, "missing": sorted(expected - fields) + absent_cells,
                           "unexpected": sorted(str(k) if k is not None else "<超宽单元格>"
                                                for k in fields - expected)})
        else:
            issues.append({"record": index, "reason": "not_an_object"})
    audit.check("export.fields", path.name, EXPORT_FIELDS, issues, "检查导出字段及每条记录的列结构",
                "按固定字段重新导出，核对空单元格与缺列。")
    return len(rows), valid


def _normalize(field, value):
    if value is None or value == "":
        return value
    if field not in INTEGER_FIELDS and field not in REAL_FIELDS:
        if not isinstance(value, str):
            raise ValueError("文本字段必须为字符串")
        return value
    text = str(value).strip()
    if isinstance(value, bool) or not NUMBER.fullmatch(text):
        raise ValueError("数值字段类型无效")
    try:
        numeric = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError("数值无法解析") from exc
    if not numeric.is_finite() or (field in INTEGER_FIELDS and numeric != numeric.to_integral_value()):
        raise ValueError("需要有限数值或整数")
    return numeric


def _index(audit, name, rows):
    indexed = {}
    duplicates = Counter()
    invalid = []
    for number, row in enumerate(rows, 1):
        try:
            value = _normalize("movie_id", row["movie_id"])
            if not isinstance(value, Decimal) or not 0 < value <= 2**63 - 1:
                raise ValueError("电影 ID 须为 SQLite 范围内的正整数")
        except ValueError:
            invalid.append({"record": number, "reason": "invalid_movie_id"})
            continue
        key = int(value)
        duplicates[key] += 1
        indexed.setdefault(key, row)
    issues = invalid + [{"movie_id": k, "records": n, "excess_rows": n - 1}
                        for k, n in duplicates.items() if n > 1]
    audit.check("export.movie_id", name, ("movie_id",), issues, "检查电影 ID 格式和唯一性",
                "从同一快照为每部电影导出一行。")
    return indexed


def _compare(audit, name, reference, actual):
    issues = [{"movie_id": k, "field": "movie_id", "difference_type": "missing_record"}
              for k in sorted(reference.keys() - actual.keys())]
    issues.extend({"movie_id": k, "field": "movie_id", "difference_type": "unexpected_record"}
                  for k in sorted(actual.keys() - reference.keys()))
    for key in sorted(reference.keys() & actual.keys()):
        for field in EXPORT_FIELDS:
            left, right = reference[key][field], actual[key][field]
            if name.endswith(".csv") and left is None and right == "" and field in NULLABLE_CSV_FIELDS:
                right = None
            try:
                left, right = _normalize(field, left), _normalize(field, right)
            except ValueError:
                kind = "invalid_value"
            else:
                if left == right:
                    continue
                kind = ("null_mismatch" if left is None or right is None else
                        "empty_string_mismatch" if left == "" or right == "" else "value_mismatch")
            issues.append({"movie_id": key, "field": field, "difference_type": kind})
    audit.check("export.values", name, EXPORT_FIELDS, issues, "与 SQLite 最新视图逐字段对账",
                "按缺行、多行、空值或值差异定位，核对生成批次和导出转换。")


def _exports(audit, data_dir, latest):
    reference = _index(audit, LATEST, latest) if latest is not None else None
    counts = {LATEST: len(latest)} if latest is not None else {}
    for name in ("latest.csv", "latest.json"):
        export = _read_export(audit, data_dir / name)
        if export is None:
            continue
        counts[name], rows = export
        indexed = _index(audit, name, rows)
        if reference is None:
            audit.record("export.values", name, EXPORT_FIELDS, "SQLite 最新视图不可用，跳过对账。", status="SKIP")
        else:
            _compare(audit, name, reference, indexed)
    audit.metrics["export_rows"] = counts
    if len(counts) < 2:
        audit.record("export.row_counts", "latest exports", (), "可读来源不足两份，跳过记录数对比。", status="SKIP")
    else:
        issues = [] if len(set(counts.values())) == 1 else [counts]
        audit.check("export.row_counts", "latest exports", (), issues, "比较可读来源的记录数",
                    "核对导出是否与数据库来自同一快照。")


def validate_candidate_rows(record_kind, rows, *, now=None):
    """Apply the existing business rules to JSON-compatible staged rows."""
    table = {"snapshot": SNAPSHOT, "board": BOARD}[record_kind]
    now = now or datetime.now().astimezone()
    audit = Audit("staging", now)
    typed_rows = []
    problems = []
    for number, supplied in enumerate(rows, 1):
        row = {}
        for field in SCHEMA[table]:
            value = supplied.get(field)
            declared = _expected_type(field)
            valid = value is None or (
                (declared == "TEXT" and isinstance(value, str))
                or (declared != "TEXT" and type(value) is int and -2**63 <= value < 2**63)
                or (declared == "REAL" and type(value) is float and math.isfinite(value))
            )
            if not valid:
                problems.append({"record": number, "field": field, "expected": declared})
            row[field] = value if valid else None
        typed_rows.append(row)
    audit.check("staging.field_types", table, SCHEMA[table], problems, "检查候选字段的 SQLite 类型",
                "核对数据解析和暂存字段映射。")
    if table == SNAPSHOT:
        _snapshot_rules(audit, typed_rows, now.date())
    else:
        _board_rules(audit, typed_rows, now.date())
    return audit.report()


def run_checks(data_dir, *, now=None):
    """Evaluate current inputs and return a JSON-compatible report dictionary."""
    root = Path(data_dir).resolve()
    now = now or datetime.now().astimezone()
    audit = Audit(root / "maoyan.db", now)
    tables = _read_database(root / "maoyan.db", audit)
    if SNAPSHOT in tables:
        _snapshot_rules(audit, tables[SNAPSHOT], now.date())
    if BOARD in tables:
        _board_rules(audit, tables[BOARD], now.date())
    _latest_rules(audit, tables)
    _exports(audit, root, tables.get(LATEST))
    return audit.report()
