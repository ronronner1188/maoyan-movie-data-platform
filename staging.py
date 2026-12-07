"""Offline staging, source completeness, and batch quality acceptance."""

import hashlib
import json
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime, timezone

import batch
from quality.checks import METRIC_UNITS, validate_candidate_rows


STAGING_DDL = """
CREATE TABLE collection_staged_records (
    staged_record_id INTEGER PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES collection_batches(batch_id),
    record_kind TEXT NOT NULL CHECK (record_kind IN ('snapshot', 'board')),
    source_key TEXT NOT NULL,
    record_key TEXT NOT NULL,
    item_key TEXT NOT NULL,
    payload_json TEXT NOT NULL CHECK (json_valid(payload_json)),
    evidence_json TEXT NOT NULL CHECK (json_valid(evidence_json)),
    content_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (batch_id, record_kind, source_key, record_key)
)
"""
BOARD_PROTECTED = (
    "movie_id", "board_type", "board_name", "board_rank",
    "board_metric", "board_metric_value", "fetch_date",
)
# Keep the candidate contract aligned with storage.BOARD_DETAIL_FIELDS without
# importing a production module that loads configuration and creates directories.
BOARD_DETAIL_FIELDS = frozenset({
    "title", "director", "star", "film_type", "country", "duration",
    "release_date", "score", "score_count", "film_url",
})
BOARD_METRIC_TYPES = {
    "classic100": "score", "word_mouth": "score", "daily_box": "box_daily",
    "na_box": "box_weekly", "want_all": "want", "want_week": "want",
}
BLOCKING_WARNINGS = frozenset({"data.date_plausibility", "snapshot.first_week_above_total"})


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _digest(value):
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _now():
    return datetime.now(timezone.utc)


def initialize_staging_schema(conn):
    """Explicitly initialize the batch and staging schemas in one transaction."""
    with batch._write(conn):
        batch.initialize_batch_schema(conn)
        name = "collection_staged_records"
        existing = batch._query(
            conn, "SELECT sql FROM main.sqlite_master WHERE name=? COLLATE NOCASE", (name,),
        ).fetchone()
        if existing is None:
            conn.execute(STAGING_DDL)
        elif existing["sql"] is None or existing["sql"].split() != STAGING_DDL.split():
            raise sqlite3.OperationalError(f"Conflicting staging schema object: {name}")


def staged_record_key(record_kind, payload):
    """Encode the business key as canonical JSON without delimiter collisions."""
    scope_fields = {"snapshot": "snapshot_date", "board": "board_type"}
    if record_kind not in scope_fields:
        raise ValueError(f"Unknown record_kind: {record_kind}")
    return _json([payload.get("movie_id"), payload.get(scope_fields[record_kind])])


def _decode_staged(row):
    result = dict(row)
    result["payload"] = json.loads(result.pop("payload_json"))
    result["evidence"] = json.loads(result.pop("evidence_json"))
    return result


def stage_record(conn, batch_id, record_kind, source_key, payload, *, item_key=None, evidence=None):
    """Stage one complete candidate. Task success is checked by the gate."""
    if not isinstance(payload, dict) or (evidence is not None and not isinstance(evidence, dict)):
        raise ValueError("Payload and evidence must be JSON objects")
    if not _nonempty(source_key):
        raise ValueError("source_key must be a nonempty string")
    record_key = staged_record_key(record_kind, payload)
    item_key = record_key if item_key is None else item_key
    if not _nonempty(item_key):
        raise ValueError("item_key must be a nonempty string")
    payload_json, evidence_json = _json(payload), _json(evidence or {})
    content_hash = _digest(payload)
    key = (batch_id, record_kind, source_key, record_key)
    with batch._write(conn):
        current = batch._require_batch(conn, batch_id)
        if current["batch_status"] != "COLLECTING":
            raise ValueError(f"Staging is locked in state {current['batch_status']}")
        now = _now().isoformat(timespec="microseconds")
        where = "batch_id=? AND record_kind=? AND source_key=? AND record_key=?"
        existing = batch._query(conn, f"SELECT * FROM main.collection_staged_records WHERE {where}", key).fetchone()
        if existing is not None and existing["item_key"] != item_key:
            raise ValueError("Duplicate candidate business key belongs to a different source task")
        result = conn.execute("""
            INSERT INTO main.collection_staged_records
                (batch_id,record_kind,source_key,record_key,item_key,payload_json,evidence_json,
                 content_hash,created_at,updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT (batch_id,record_kind,source_key,record_key) DO UPDATE SET
                payload_json=excluded.payload_json, evidence_json=excluded.evidence_json,
                content_hash=excluded.content_hash, updated_at=excluded.updated_at
            WHERE payload_json<>excluded.payload_json OR evidence_json<>excluded.evidence_json
                  OR content_hash<>excluded.content_hash
        """, (*key, item_key, payload_json, evidence_json, content_hash, now, now))
        if result.rowcount:
            batch.invalidate_candidate_validation(conn, batch_id)
        row = batch._query(conn, f"SELECT * FROM main.collection_staged_records WHERE {where}", key).fetchone()
        return _decode_staged(row)


def record_candidate_success(conn, batch_id, record_kind, source_key, item_key, payload, *, evidence=None):
    """Complete an attempted task and stage its result in the same transaction."""
    with batch._write(conn):
        options = {} if evidence is None else {"evidence": evidence}
        batch.update_batch_item(conn, batch_id, source_key, record_kind, item_key, "SUCCEEDED",
                                payload=payload, **options)
        return stage_record(conn, batch_id, record_kind, source_key, payload, item_key=item_key, evidence=evidence)


def _staged_rows(conn, batch_id):
    return batch._query(conn, """
        SELECT * FROM main.collection_staged_records WHERE batch_id=?
        ORDER BY record_kind, source_key, record_key
    """, (batch_id,)).fetchall()


def get_staged_records(conn, batch_id):
    return [_decode_staged(row) for row in _staged_rows(conn, batch_id)]


def _nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def _valid_keys(keys):
    return isinstance(keys, list) and all(_nonempty(key) for key in keys) and len(set(keys)) == len(keys)


def _source_contract(spec):
    """Resolve scope from an explicit count, item set, or source evidence."""
    raw_keys = spec.get("expected_item_keys")
    count = spec.get("expected_count")
    evidence = spec.get("completion_evidence")
    issues = []
    keys = None
    if raw_keys is not None:
        if _valid_keys(raw_keys):
            keys = set(raw_keys)
        else:
            issues.append("invalid_expected_item_keys")
    if count is not None and (type(count) is not int or count < 0):
        issues.append("invalid_expected_count")
        count = None
    if evidence is not None:
        usable = (isinstance(evidence, dict)
                  and evidence.get("kind") in ("pagination_end", "source_end", "source_manifest")
                  and _nonempty(evidence.get("source_ref"))
                  and _valid_keys(evidence.get("item_keys"))
                  and (evidence["kind"] == "source_manifest" or _nonempty(evidence.get("terminal_marker"))))
        if not usable:
            issues.append("invalid_completion_evidence")
        else:
            evidence_keys = set(evidence["item_keys"])
            if keys is not None and keys != evidence_keys:
                issues.append("completion_evidence_key_mismatch")
            else:
                keys = evidence_keys
    if keys is not None:
        if count is not None and count != len(keys):
            issues.append("expected_count_key_mismatch")
        count = len(keys)
    return keys, count, issues


def _source_result(spec, items, records):
    expected_keys, expected_count, issues = _source_contract(spec)
    # Other item kinds can model list requests; their terminal state still matters.
    tasks = [item for item in items if item["item_kind"] in ("snapshot", "board")]
    task_keys = Counter(item["item_key"] for item in tasks)
    successful = {item["item_key"] for item in tasks if item["item_status"] == "SUCCEEDED"}
    staged = Counter(record["item_key"] for record in records)
    failed = [item["item_key"] for item in items if item["item_status"] == "FAILED"]
    unfinished = [item["item_key"] for item in items if item["item_status"] in ("PENDING", "RUNNING")]
    skipped = [item["item_key"] for item in items if item["item_status"] == "SKIPPED"]
    if failed:
        issues.append("failed_tasks")
    if unfinished:
        issues.append("unfinished_tasks")
    if skipped:
        issues.append("skipped_tasks")
    confirmed_empty = expected_count == 0 and spec.get("completion_evidence") is not None and not issues
    if not items and not confirmed_empty:
        issues.append("source_missing")
    if any(n > 1 for n in task_keys.values()) or any(n > 1 for n in staged.values()):
        issues.append("duplicate_task_or_candidate")
    missing_tasks = sorted(expected_keys - task_keys.keys()) if expected_keys is not None else []
    extra_tasks = sorted(task_keys.keys() - expected_keys) if expected_keys is not None else []
    if missing_tasks or extra_tasks:
        issues.append("expected_tasks_mismatch")
    if successful != set(staged):
        issues.append("successful_task_candidate_mismatch")
    if expected_count is not None and any(n != expected_count for n in (len(tasks), len(successful), len(records))):
        issues.append("expected_count_mismatch")

    uncertainty = expected_count is None
    if uncertainty:
        status = "UNVERIFIABLE"
        issues.append("unknown_source_scope")
    else:
        status = "INCOMPLETE" if issues else "COMPLETE"
    return {
        "source_key": spec["source_key"], "required": spec.get("required", True), "status": status,
        "expected_count": expected_count, "registered_count": len(tasks), "success_count": len(successful),
        "candidate_count": len(records), "missing_tasks": missing_tasks, "extra_tasks": extra_tasks,
        "failed_tasks": failed, "unfinished_tasks": unfinished, "skipped_tasks": skipped,
        "issues": issues,
    }


def _completeness(current, items, records):
    manifest = current["source_manifest"]
    specs = (
        manifest.get("sources") if isinstance(manifest, dict)
        and type(manifest.get("version")) is int and manifest["version"] == 1 else None
    )
    if not isinstance(specs, list) or not specs:
        return {"status": "UNVERIFIABLE", "issues": ["missing_versioned_source_manifest"],
                "required_sources": [], "optional_sources": [], "unfinished_tasks": []}
    by_source = {}
    issues = []
    for spec in specs:
        if (not isinstance(spec, dict) or not _nonempty(spec.get("source_key"))
                or type(spec.get("required", True)) is not bool):
            issues.append("invalid_source_spec")
            continue
        key = spec["source_key"]
        if key in by_source:
            issues.append("duplicate_source_spec")
            continue
        by_source[key] = spec

    source_items, source_rows = defaultdict(list), defaultdict(list)
    for item in items:
        source_items[item["source_key"]].append(item)
    for record in records:
        source_rows[record["source_key"]].append(record)
    undeclared = sorted((source_items.keys() | source_rows.keys()) - by_source.keys())
    if undeclared:
        issues.append("undeclared_sources")
    required, optional = [], []
    for key, spec in by_source.items():
        result = _source_result(spec, source_items[key], source_rows[key])
        (required if result["required"] else optional).append(result)
    unfinished = [{"source_key": item["source_key"], "item_key": item["item_key"]}
                  for item in items if item["item_status"] in ("PENDING", "RUNNING")]
    if unfinished:
        issues.append("unfinished_tasks")
    totals = {field: sum(s[field] for s in required)
              for field in ("registered_count", "success_count", "candidate_count")}
    known = [s["expected_count"] for s in required]
    totals["expected_count"] = sum(known) if known and None not in known else None
    batch_count = current["expected_count"]
    if batch_count is not None and batch_count != totals["candidate_count"]:
        issues.append("batch_expected_count_mismatch")

    if issues or any(x["status"] == "INCOMPLETE" for x in required):
        status = "INCOMPLETE"
    elif not required or any(x["status"] == "UNVERIFIABLE" for x in required):
        status = "UNVERIFIABLE"
    else:
        status = "COMPLETE"
    return {"status": status, "issues": issues, "required_sources": required, "optional_sources": optional,
            "required_totals": totals, "undeclared_sources": undeclared, "unfinished_tasks": unfinished}


def validate_source_completeness(conn, batch_id):
    current = batch._require_batch(conn, batch_id)
    return _completeness(current, batch.get_batch_items(conn, batch_id), _staged_rows(conn, batch_id))


def _quality(current, items, records, now):
    failures = []
    candidates = defaultdict(list)
    keys = Counter()
    links = Counter()
    task_by_key = {(r["source_key"], r["item_kind"], r["item_key"]): r for r in items}
    for record in records:
        identity = {"source_key": record["source_key"], "record_key": record["record_key"],
                    "record_kind": record["record_kind"], "item_key": record["item_key"]}
        reasons = []
        link = (record["source_key"], record["record_kind"], record["item_key"])
        links[link] += 1
        task = task_by_key.get(link)
        if task is None or task["item_status"] != "SUCCEEDED":
            reasons.append("no_successful_task")
        try:
            row = _decode_staged(record)
            payload, evidence = row["payload"], row["evidence"]
            if not isinstance(payload, dict) or not isinstance(evidence, dict):
                raise ValueError("Expected JSON objects")
            content_hash = _digest(payload)
            if _json(payload) != record["payload_json"] or _json(evidence) != record["evidence_json"]:
                reasons.append("noncanonical_candidate_json")
        except (ValueError, TypeError):
            failures.append({**identity, "reasons": [*reasons, "invalid_candidate_json"]})
            continue
        if row["content_hash"] != content_hash:
            reasons.append("content_hash_mismatch")
        kind = row["record_kind"]
        key = staged_record_key(kind, payload)
        keys[(kind, key)] += 1
        if key != row["record_key"]:
            reasons.append("record_key_mismatch")
        if current["task_type"] in ("snapshot", "board") and current["task_type"] != kind:
            reasons.append("record_kind_outside_batch")
        previous = task["payload_json"] if task else None
        if isinstance(previous, dict) and any(
            field in previous and previous[field] != payload.get(field)
            for field in ("movie_id", "snapshot_date" if kind == "snapshot" else "board_type")
        ):
            reasons.append("task_identity_mismatch")
        if kind == "snapshot":
            if current["snapshot_date"] is not None and payload.get("snapshot_date") != current["snapshot_date"]:
                reasons.append("snapshot_date_outside_batch")
        else:
            reasons.extend(_board_candidate_issues(payload, evidence))
        candidates[kind].append(payload)
        if reasons:
            failures.append({**identity, "reasons": reasons})
    for (kind, key), count in keys.items():
        if count > 1:
            failures.append({"record_kind": kind, "record_key": key, "count": count,
                             "reasons": ["duplicate_business_key"]})
    for (source, kind, item), count in links.items():
        if count > 1:
            failures.append({"source_key": source, "record_kind": kind, "item_key": item,
                             "count": count, "reasons": ["multiple_records_for_task"]})

    results = [result for kind, rows in candidates.items()
               for result in validate_candidate_rows(kind, rows, now=now)["results"]]
    if failures:
        results.append({"rule": "staging.candidate_integrity", "severity": "ERROR", "status": "ERROR",
                        "occurrences": len(failures), "details": failures})
    summary = Counter(item["severity"] for item in results)
    return {"candidate_count": len(records), "results": results,
            "error_count": summary["ERROR"], "warning_count": summary["WARNING"]}


def _board_candidate_issues(payload, evidence):
    issues = []
    rank = payload.get("board_rank")
    if not isinstance(rank, str) or not rank.isascii() or not rank.isdecimal() or not rank.strip("0"):
        issues.append("invalid_board_rank")
    metric, metric_value = payload.get("board_metric"), payload.get("board_metric_value")
    board_type = payload.get("board_type")
    expected = BOARD_METRIC_TYPES.get(board_type) if isinstance(board_type, str) else None
    if not isinstance(metric, str) or metric not in METRIC_UNITS or (expected is not None and expected != metric):
        issues.append("invalid_board_metric")
    elif type(metric_value) in (int, float) and (
        (metric == "score" and metric_value > 10)
        or (metric == "want" and type(metric_value) is float and not metric_value.is_integer())
    ):
        issues.append("invalid_board_metric_value")

    card = evidence.get("card")
    if not isinstance(card, dict) or not all(field in card for field in BOARD_PROTECTED):
        issues.append("missing_protected_card_evidence")
    else:
        changes = {f for f in card.keys() | payload.keys() if f not in card or f not in payload or card[f] != payload[f]}
        if changes.intersection(BOARD_PROTECTED):
            issues.append("protected_card_fields_changed")
        if changes - BOARD_DETAIL_FIELDS:
            issues.append("detail_changed_non_allowlisted_fields")
    return issues


def validate_staged_data(conn, batch_id, *, now=None):
    current = batch._require_batch(conn, batch_id)
    return _quality(current, batch.get_batch_items(conn, batch_id), _staged_rows(conn, batch_id), now or _now())


def _assess_gate(current, items, records, strict, now):
    completeness = _completeness(current, items, records)
    quality = _quality(current, items, records, now)
    source_warnings = [
        {"rule": "staging.optional_source", "source_key": item["source_key"], "reasons": item["issues"]}
        for item in completeness["optional_sources"] if item["status"] != "COMPLETE"
    ]
    warnings = [r for r in quality["results"] if r["severity"] == "WARNING"]
    blocking_warnings = sorted({r["rule"] for r in warnings if strict or r["rule"] in BLOCKING_WARNINGS}
                               | ({"staging.optional_source"} if strict and source_warnings else set()))
    reasons = []
    if completeness["status"] != "COMPLETE":
        reasons.append("source_completeness_failed")
    if quality["error_count"]:
        reasons.append("candidate_quality_errors")
    if blocking_warnings:
        reasons.append("blocking_warnings")
    # Also block running tasks when the manifest could not be parsed.
    running = any(item["item_status"] == "RUNNING" for item in items)
    if running and "source_completeness_failed" not in reasons:
        reasons.append("unfinished_tasks")

    status = "REJECTED" if reasons else "PASSED"
    candidate_hash = _digest([
        [r[field] for field in ("record_kind", "source_key", "record_key", "item_key",
                                "payload_json", "evidence_json", "content_hash")]
        for r in records
    ])
    input_hash = _digest({
        "scope": current["target_scope"], "task_type": current["task_type"],
        "snapshot_date": current["snapshot_date"], "source_manifest": current["source_manifest"],
        "expected_count": current["expected_count"], "items": items,
    })
    result = {
        "input_hash": input_hash,
        "version": 1, "checked_at": now.isoformat(), "status": status,
        "passed": status == "PASSED", "strict": strict, "reasons": reasons,
        "candidate_hash": candidate_hash, "completeness": completeness, "quality": quality,
        "optional_source_warnings": source_warnings, "blocking_warnings": blocking_warnings,
        "eligible_sources": sorted(
            item["source_key"] for side in ("required_sources", "optional_sources")
            for item in completeness[side] if item["status"] == "COMPLETE"
        ) if status == "PASSED" else [],
    }
    return result


def inspect_batch_gate(conn, batch_id, *, strict=False, now=None):
    """Reassess current evidence without changing batch state or metadata."""
    current = batch._require_batch(conn, batch_id)
    return _assess_gate(current, batch.get_batch_items(conn, batch_id),
                        _staged_rows(conn, batch_id), strict, now or _now())


def evaluate_batch_gate(conn, batch_id, *, strict=False, now=None):
    """Freeze and validate one batch, storing PASSED or REJECTED atomically."""
    now = now or _now()
    with batch._write(conn):
        current = batch._require_batch(conn, batch_id)
        if current["batch_status"] not in ("COLLECTING", "VALIDATING"):
            raise ValueError("Only a collecting or validating batch can enter the gate")
        items, records = batch.get_batch_items(conn, batch_id), _staged_rows(conn, batch_id)
        result = _assess_gate(current, items, records, strict, now)
        if current["batch_status"] == "COLLECTING":
            # The internal gate path can record a rejected assessment of an active
            # batch; both transitions are in the same transaction.
            batch.update_batch_status(conn, batch_id, "VALIDATING", _gate=batch._STAGING_GATE)
        batch.update_batch_status(conn, batch_id, result["status"], quality_result=result,
                                  candidate_hash=result["candidate_hash"], _gate=batch._STAGING_GATE)
        return result


def get_batch_validation_result(conn, batch_id):
    return batch._require_batch(conn, batch_id)["quality_result"]


def get_resumable_items(conn, batch_id):
    """Return pending and failed work after explicit batch.resume_batch()."""
    if batch._require_batch(conn, batch_id)["batch_status"] != "COLLECTING":
        raise ValueError("Resume the batch before selecting work to retry")
    return [item for item in batch.get_batch_items(conn, batch_id)
            if item["item_status"] in ("PENDING", "FAILED")]
