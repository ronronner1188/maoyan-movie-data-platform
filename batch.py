"""SQLite batch metadata and collection tasks. All writes use a caller-owned connection.

Call initialize_batch_schema explicitly. A transition to PUBLISHED records
metadata only; this module does not validate or publish business data.
"""

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import date, datetime, timezone
from types import MappingProxyType
from typing import Any, Iterator


BATCH_TRANSITIONS = MappingProxyType({
    "CREATED": frozenset({"COLLECTING", "FAILED"}),
    "COLLECTING": frozenset({"VALIDATING", "FAILED"}),
    "VALIDATING": frozenset({"PASSED", "REJECTED", "FAILED"}),
    "PASSED": frozenset({"PUBLISHED", "FAILED"}),
    "FAILED": frozenset(),  # Only resume_batch can leave FAILED.
    "REJECTED": frozenset(),
    "PUBLISHED": frozenset(),
})
ITEM_RESULTS = {
    "PENDING": frozenset({"SKIPPED"}),
    "RUNNING": frozenset({"SUCCEEDED", "FAILED", "SKIPPED"}),
}
_UNSET = object()
_STAGING_GATE = object()
_PUBLICATION_COMMIT = object()

_SCHEMA = (
    ("collection_batches", """
CREATE TABLE collection_batches (
    batch_id TEXT NOT NULL PRIMARY KEY,
    task_type TEXT NOT NULL CHECK (length(trim(task_type)) > 0),
    batch_status TEXT NOT NULL CHECK (batch_status IN
        ('CREATED','COLLECTING','VALIDATING','PASSED','PUBLISHED','REJECTED','FAILED')),
    target_scope TEXT NOT NULL CHECK (json_valid(target_scope)),
    snapshot_date TEXT,
    source_manifest TEXT NOT NULL CHECK (json_valid(source_manifest)),
    expected_count INTEGER CHECK (expected_count IS NULL OR
        (typeof(expected_count) = 'integer' AND expected_count >= 0)),
    actual_count INTEGER NOT NULL DEFAULT 0 CHECK (actual_count >= 0),
    success_count INTEGER NOT NULL DEFAULT 0 CHECK (success_count >= 0),
    failed_count INTEGER NOT NULL DEFAULT 0 CHECK (failed_count >= 0),
    quality_result TEXT CHECK (quality_result IS NULL OR json_valid(quality_result)),
    candidate_hash TEXT,
    failure_stage TEXT,
    failure_reason TEXT,
    parent_batch_id TEXT REFERENCES collection_batches(batch_id),
    state_history TEXT NOT NULL CHECK (json_valid(state_history)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT
)"""),
    ("collection_batch_items", """
CREATE TABLE collection_batch_items (
    item_id INTEGER PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES collection_batches(batch_id),
    source_key TEXT NOT NULL CHECK (length(trim(source_key)) > 0),
    item_kind TEXT NOT NULL CHECK (length(trim(item_kind)) > 0),
    item_key TEXT NOT NULL CHECK (length(trim(item_key)) > 0),
    item_status TEXT NOT NULL CHECK (item_status IN
        ('PENDING','RUNNING','SUCCEEDED','FAILED','SKIPPED')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    payload_json TEXT CHECK (payload_json IS NULL OR json_valid(payload_json)),
    evidence_json TEXT CHECK (evidence_json IS NULL OR json_valid(evidence_json)),
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (batch_id, source_key, item_kind, item_key)
)"""),
    ("idx_collection_batches_status",
     "CREATE INDEX idx_collection_batches_status ON collection_batches (batch_status, created_at)"),
    ("idx_collection_batches_parent",
     "CREATE INDEX idx_collection_batches_parent ON collection_batches (parent_batch_id)"),
    ("idx_collection_batch_items_status",
     "CREATE INDEX idx_collection_batch_items_status ON collection_batch_items (batch_id, item_status)"),
)

_BATCH_JSON = ("target_scope", "source_manifest", "quality_result", "state_history")
_ITEM_JSON = ("payload_json", "evidence_json")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _text(value: str, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a nonempty string")
    return value


def _count(value: int | None) -> int | None:
    if value is not None and (type(value) is not int or value < 0):
        raise ValueError("expected_count must be a nonnegative integer or None")
    return value


def _snapshot_date(value: date | str | None) -> str | None:
    if value is None:
        return None
    if type(value) is date:
        return value.isoformat()
    if isinstance(value, str) and date.fromisoformat(value).isoformat() == value:
        return value
    raise ValueError("snapshot_date must be a date or YYYY-MM-DD")


def _encode(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _decode(row: sqlite3.Row, fields: tuple[str, ...]) -> dict[str, Any]:
    data = dict(row)
    for field in fields:
        if data[field] is not None:
            data[field] = json.loads(data[field])
    return data


def _query(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> sqlite3.Cursor:
    cursor = conn.cursor()
    cursor.row_factory = sqlite3.Row
    return cursor.execute(sql, params)


@contextmanager
def _write(conn: sqlite3.Connection) -> Iterator[None]:
    conn.execute("PRAGMA foreign_keys = ON")
    if _query(conn, "PRAGMA foreign_keys").fetchone()[0] != 1:
        raise sqlite3.OperationalError("Enable SQLite foreign keys before starting a transaction")
    if conn.in_transaction:
        # A caller may combine several operations in its own transaction.
        savepoint = f"batch_{uuid.uuid4().hex}"
        conn.execute(f"SAVEPOINT {savepoint}")
        try:
            yield
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        except BaseException:
            conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
            raise
    else:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise


def initialize_batch_schema(conn: sqlite3.Connection) -> None:
    """Create only the batch tables and indexes, atomically and explicitly.

    Raise on a same-named object with an incompatible definition.
    """
    with _write(conn):
        for name, ddl in _SCHEMA:
            existing = _query(conn, "SELECT sql FROM main.sqlite_master WHERE name = ? COLLATE NOCASE",
                              (name,)).fetchone()
            if existing is None:
                conn.execute(ddl)
            elif existing["sql"] is None or existing["sql"].split() != ddl.split():
                raise sqlite3.OperationalError(f"Conflicting batch schema object: {name}")


def create_batch(
    conn: sqlite3.Connection, task_type: str, *, target_scope: Any = None,
    snapshot_date: date | str | None = None, source_manifest: Any = None,
    expected_count: int | None = None, parent_batch_id: str | None = None,
) -> dict[str, Any]:
    """Create a batch in CREATED state and return the stored record."""
    params = (
        uuid.uuid4().hex, _text(task_type, "task_type"),
        _encode({} if target_scope is None else target_scope), _snapshot_date(snapshot_date),
        _encode({} if source_manifest is None else source_manifest), _count(expected_count),
        parent_batch_id,
    )
    with _write(conn):
        now = _now()
        conn.execute("""
            INSERT INTO main.collection_batches (
                batch_id, task_type, batch_status, target_scope, snapshot_date,
                source_manifest, expected_count, parent_batch_id, state_history,
                created_at, updated_at
            ) VALUES (?, ?, 'CREATED', ?, ?, ?, ?, ?, ?, ?, ?)
        """, (*params, _encode([{"status": "CREATED", "at": now}]), now, now))
        return _require_batch(conn, params[0])


def get_batch(conn: sqlite3.Connection, batch_id: str) -> dict[str, Any] | None:
    row = _query(conn, "SELECT * FROM main.collection_batches WHERE batch_id = ?", (batch_id,)).fetchone()
    return None if row is None else _decode(row, _BATCH_JSON)


def _require_batch(conn: sqlite3.Connection, batch_id: str) -> dict[str, Any]:
    batch = get_batch(conn, batch_id)
    if batch is None:
        raise KeyError(f"Unknown batch: {batch_id}")
    return batch


def list_batches(
    conn: sqlite3.Connection, *, status: str | None = None, task_type: str | None = None,
    parent_batch_id: str | None = None,
) -> list[dict[str, Any]]:
    """List batches newest first, with optional exact-match filters."""
    if status is not None and status not in BATCH_TRANSITIONS:
        raise ValueError(f"Unknown batch state: {status}")
    filters = {"batch_status": status, "task_type": task_type, "parent_batch_id": parent_batch_id}
    active = [(field, value) for field, value in filters.items() if value is not None]
    where = " WHERE " + " AND ".join(f"{field} = ?" for field, _ in active) if active else ""
    rows = _query(conn, f"SELECT * FROM main.collection_batches{where} ORDER BY created_at DESC, batch_id",
                  tuple(value for _, value in active))
    return [_decode(row, _BATCH_JSON) for row in rows]


def _set_batch_state(conn, batch, status, now, *, event_details=None, **changes):
    event = {"status": status, "at": now, **(event_details or {})}
    if status == "FAILED":
        event.update(failure_stage=changes["failure_stage"], failure_reason=changes["failure_reason"])
    history = _encode([*batch["state_history"], event])
    completed = now if status in {"FAILED", "REJECTED", "PUBLISHED"} else None
    columns = {
        "batch_status": status, "state_history": history, "updated_at": now,
        "completed_at": completed, **changes,
    }
    assignments = ", ".join(f"{field} = ?" for field in columns)
    result = conn.execute(f"""
        UPDATE main.collection_batches SET {assignments}
        WHERE batch_id = ? AND batch_status = ?
    """, (*columns.values(), batch["batch_id"], batch["batch_status"]))
    if result.rowcount != 1:
        raise RuntimeError("Batch state changed while writing")


def update_batch_status(
    conn: sqlite3.Connection, batch_id: str, new_status: str, *,
    source_manifest: Any = _UNSET, expected_count: Any = _UNSET,
    quality_result: Any = _UNSET, candidate_hash: Any = _UNSET,
    failure_stage: str | None = None, failure_reason: str | None = None,
    _gate=None, _publication=None,
) -> dict[str, Any]:
    """Apply an allowed transition and update optional manifest metadata atomically."""
    with _write(conn):
        batch = _require_batch(conn, batch_id)
        current = batch["batch_status"]
        if new_status not in BATCH_TRANSITIONS[current]:
            raise ValueError(f"Invalid batch transition: {current} -> {new_status}")
        if new_status == "PASSED" and _gate is not _STAGING_GATE and _query(conn, """
            SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='collection_staged_records'
        """).fetchone():
            raise ValueError("Staged batches must pass evaluate_batch_gate")
        if new_status == "VALIDATING" and _gate is not _STAGING_GATE and _query(conn, """
            SELECT 1 FROM main.collection_batch_items
            WHERE batch_id = ? AND item_status = 'RUNNING' LIMIT 1
        """, (batch_id,)).fetchone():
            raise ValueError("Complete active item attempts before validation")

        if new_status == "PUBLISHED" and _publication is not _PUBLICATION_COMMIT and _query(conn, """
            SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='publication_records'
        """).fetchone():
            raise ValueError("Publishing requires the formal SQLite transaction")
        if new_status == "PUBLISHED" and any(
            value is not _UNSET for value in (source_manifest, expected_count, quality_result, candidate_hash)
        ):
            raise ValueError("Publishing the batch state cannot change validated metadata")

        changes = {}
        if source_manifest is not _UNSET:
            changes["source_manifest"] = _encode(source_manifest)
        if expected_count is not _UNSET:
            changes["expected_count"] = _count(expected_count)
        if quality_result is not _UNSET:
            changes["quality_result"] = _encode(quality_result)
        if candidate_hash is not _UNSET:
            changes["candidate_hash"] = None if candidate_hash is None else _text(candidate_hash, "candidate_hash")
        if new_status == "FAILED":
            changes["failure_stage"] = current if failure_stage is None else _text(failure_stage, "failure_stage")
            changes["failure_reason"] = _text(failure_reason, "failure_reason")
        elif failure_stage is not None or failure_reason is not None:
            raise ValueError("Failure metadata requires a transition to FAILED")
        _set_batch_state(conn, batch, new_status, _now(), **changes)
        return _require_batch(conn, batch_id)


def record_source_manifest(
    conn: sqlite3.Connection, batch_id: str, source_manifest: Any, *, expected_count: Any = _UNSET,
) -> dict[str, Any]:
    """Store source discovery evidence during collection and invalidate acceptance."""
    with _write(conn):
        current = _require_batch(conn, batch_id)
        if current["batch_status"] != "COLLECTING":
            raise ValueError("Source manifest can only change while collecting")
        count = current["expected_count"] if expected_count is _UNSET else _count(expected_count)
        conn.execute("""
            UPDATE main.collection_batches SET source_manifest=?, expected_count=?,
                quality_result=NULL, candidate_hash=NULL, updated_at=? WHERE batch_id=?
        """, (_encode(source_manifest), count, _now(), batch_id))
        return _require_batch(conn, batch_id)


def invalidate_candidate_validation(conn: sqlite3.Connection, batch_id: str) -> None:
    """Clear previous acceptance when a collecting batch's staged data changes."""
    with _write(conn):
        current = _require_batch(conn, batch_id)
        if current["batch_status"] != "COLLECTING":
            raise ValueError("Candidate validation can only be invalidated while collecting")
        conn.execute("""
            UPDATE main.collection_batches SET quality_result=NULL, candidate_hash=NULL, updated_at=?
            WHERE batch_id=?
        """, (_now(), batch_id))


def resume_batch(conn: sqlite3.Connection, batch_id: str) -> dict[str, Any]:
    """Resume FAILED work, preserving failed attempts and transition history."""
    with _write(conn):
        batch = _require_batch(conn, batch_id)
        if batch["batch_status"] != "FAILED":
            raise ValueError("Only FAILED batches may be resumed")
        now = _now()
        interrupted = [dict(row) for row in _query(conn, """
            SELECT source_key, item_kind, item_key, item_status, attempts, last_error
            FROM main.collection_batch_items
            WHERE batch_id=? AND item_status IN ('FAILED', 'RUNNING') ORDER BY item_id
        """, (batch_id,))]
        _set_batch_state(conn, batch, "COLLECTING", now, candidate_hash=None, quality_result=None,
                         event_details={"resumed_items": interrupted})
        conn.execute("""
            UPDATE main.collection_batch_items
            SET item_status = 'FAILED', last_error = ?, updated_at = ?
            WHERE batch_id = ? AND item_status = 'RUNNING'
        """, (batch["failure_reason"], now, batch_id))
        _refresh_counts(conn, batch_id, now)
        return _require_batch(conn, batch_id)


def _refresh_counts(conn, batch_id, now):
    conn.execute("""
        UPDATE main.collection_batches SET
            (actual_count, success_count, failed_count) = (
                SELECT COUNT(CASE WHEN attempts > 0 THEN 1 END),
                       COUNT(CASE WHEN item_status = 'SUCCEEDED' THEN 1 END),
                       COUNT(CASE WHEN item_status = 'FAILED' THEN 1 END)
                FROM main.collection_batch_items WHERE batch_id = ?
            ), updated_at = ?
        WHERE batch_id = ?
    """, (batch_id, now, batch_id))


def _item_key(batch_id, source_key, item_kind, item_key):
    return (batch_id, _text(source_key, "source_key"), _text(item_kind, "item_kind"),
            _text(item_key, "item_key"))


def _require_item(conn, key):
    row = _query(conn, """
        SELECT * FROM main.collection_batch_items
        WHERE batch_id = ? AND source_key = ? AND item_kind = ? AND item_key = ?
    """, key).fetchone()
    if row is None:
        raise KeyError(f"Unknown batch item: {key}")
    return _decode(row, _ITEM_JSON)


def _require_collecting(conn, batch_id, *, planning=False):
    status = _require_batch(conn, batch_id)["batch_status"]
    if status != "COLLECTING" and not (planning and status == "CREATED"):
        raise ValueError(f"Batch tasks are locked in state {status}")


def register_batch_item(
    conn: sqlite3.Connection, batch_id: str, source_key: str, item_kind: str, item_key: str, *,
    evidence: Any = _UNSET,
) -> dict[str, Any]:
    """Register a pending task. A repeated registration can refresh its evidence."""
    key = _item_key(batch_id, source_key, item_kind, item_key)
    with _write(conn):
        _require_collecting(conn, batch_id, planning=True)
        now = _now()
        conn.execute("""
            INSERT INTO main.collection_batch_items
                (batch_id, source_key, item_kind, item_key, item_status,
                 evidence_json, created_at, updated_at)
            VALUES (?, ?, ?, ?, 'PENDING', ?, ?, ?)
            ON CONFLICT (batch_id, source_key, item_kind, item_key) DO UPDATE SET
                evidence_json = excluded.evidence_json, updated_at = excluded.updated_at
            WHERE excluded.evidence_json IS NOT NULL
        """, (*key, None if evidence is _UNSET else _encode(evidence), now, now))
        return _require_item(conn, key)


def record_item_attempt(
    conn: sqlite3.Connection, batch_id: str, source_key: str, item_kind: str, item_key: str,
) -> dict[str, Any]:
    """Record the start of an actual attempt and increment attempts once."""
    key = _item_key(batch_id, source_key, item_kind, item_key)
    with _write(conn):
        _require_collecting(conn, batch_id)
        now = _now()
        result = conn.execute("""
            UPDATE main.collection_batch_items
            SET item_status = 'RUNNING', attempts = attempts + 1, updated_at = ?
            WHERE batch_id = ? AND source_key = ? AND item_kind = ? AND item_key = ?
              AND item_status IN ('PENDING', 'FAILED')
        """, (now, *key))
        if result.rowcount != 1:
            item = _require_item(conn, key)
            raise ValueError(f"Cannot start an attempt from {item['item_status']}")
        _refresh_counts(conn, batch_id, now)
        return _require_item(conn, key)


def update_batch_item(
    conn: sqlite3.Connection, batch_id: str, source_key: str, item_kind: str, item_key: str,
    item_status: str, *, payload: Any = _UNSET, evidence: Any = _UNSET,
    last_error: str | None = None,
) -> dict[str, Any]:
    """Finish or skip an existing task without changing its attempt count."""
    key = _item_key(batch_id, source_key, item_kind, item_key)
    with _write(conn):
        _require_collecting(conn, batch_id)
        item = _require_item(conn, key)
        if item_status not in ITEM_RESULTS.get(item["item_status"], ()):
            raise ValueError(f"Invalid item transition: {item['item_status']} -> {item_status}")
        if item_status == "SUCCEEDED" and payload is _UNSET:
            raise ValueError("A succeeded task requires a payload")
        if item_status != "SUCCEEDED" and payload is not _UNSET:
            raise ValueError("Only a succeeded task accepts a payload")
        error = item["last_error"]
        if item_status == "FAILED":
            error = _text(last_error, "last_error")
        elif last_error is not None:
            raise ValueError("last_error requires a failed task")
        now = _now()
        conn.execute("""
            UPDATE main.collection_batch_items
            SET item_status = ?, payload_json = ?, evidence_json = COALESCE(?, evidence_json),
                last_error = ?, updated_at = ?
            WHERE batch_id = ? AND source_key = ? AND item_kind = ? AND item_key = ?
        """, (item_status, None if payload is _UNSET else _encode(payload),
              None if evidence is _UNSET else _encode(evidence), error, now, *key))
        _refresh_counts(conn, batch_id, now)
        return _require_item(conn, key)


def get_batch_items(conn: sqlite3.Connection, batch_id: str) -> list[dict[str, Any]]:
    rows = _query(conn, """
        SELECT * FROM main.collection_batch_items WHERE batch_id = ? ORDER BY item_id
    """, (batch_id,))
    return [_decode(row, _ITEM_JSON) for row in rows]


def get_failed_items(conn: sqlite3.Connection, batch_id: str) -> list[dict[str, Any]]:
    rows = _query(conn, """
        SELECT * FROM main.collection_batch_items
        WHERE batch_id = ? AND item_status = 'FAILED' ORDER BY item_id
    """, (batch_id,))
    return [_decode(row, _ITEM_JSON) for row in rows]
