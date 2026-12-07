"""Transactional SQLite publication and recoverable versioned exports."""

import csv
import hashlib
import io
import json
import os
import sqlite3
import tempfile
import uuid
from datetime import date
from pathlib import Path

import batch
import staging
from quality.checks import BOARD_FIELDS, EXPORT_FIELDS, Audit, _structure, validate_candidate_rows


PUBLICATION_DDL = """
CREATE TABLE publication_records (
    publication_id TEXT NOT NULL PRIMARY KEY,
    batch_id TEXT NOT NULL UNIQUE REFERENCES collection_batches(batch_id),
    publication_status TEXT NOT NULL CHECK (publication_status IN
        ('PREPARING','DB_COMMITTED','EXPORTING','COMPLETE','FAILED')),
    target_scope TEXT NOT NULL CHECK (json_valid(target_scope)),
    candidate_hash TEXT NOT NULL,
    input_hash TEXT NOT NULL,
    base_hash TEXT NOT NULL,
    commit_order INTEGER UNIQUE,
    published_at TEXT,
    exported_at TEXT,
    export_root TEXT NOT NULL,
    export_path TEXT,
    manifest_hash TEXT,
    export_payload TEXT CHECK (export_payload IS NULL OR json_valid(export_payload)),
    export_payload_hash TEXT,
    detail_conflicts TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(detail_conflicts)),
    error_message TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""
BOARD_COLUMNS = tuple(field for field in BOARD_FIELDS if field != "id")
SNAPSHOT_COLUMNS = ("snapshot_date", *EXPORT_FIELDS)
_PUBLICATION_JSON = ("target_scope", "export_payload", "detail_conflicts")
_VERSION_FILES = ("latest.csv", "latest.json", "manifest.json")


class PublicationError(RuntimeError):
    """A publication or export could not advance safely."""


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _digest(value):
    return _sha(_json(value).encode("utf-8"))


def _json_bytes(value):
    return (_json(value) + "\n").encode("utf-8")


def initialize_publication_schema(conn):
    """Initialize the batch, staging, and publication records explicitly."""
    with batch._write(conn):
        staging.initialize_staging_schema(conn)
        existing = batch._query(conn, """
            SELECT sql FROM main.sqlite_master WHERE name='publication_records' COLLATE NOCASE
        """).fetchone()
        if existing is None:
            conn.execute(PUBLICATION_DDL)
        elif existing["sql"] is None or existing["sql"].split() != PUBLICATION_DDL.split():
            raise sqlite3.OperationalError("Conflicting publication_records schema")


def get_publication(conn, batch_id):
    row = batch._query(conn, "SELECT * FROM main.publication_records WHERE batch_id=?", (batch_id,)).fetchone()
    return None if row is None else batch._decode(row, _PUBLICATION_JSON)


def list_publications(conn):
    rows = batch._query(conn, "SELECT * FROM main.publication_records ORDER BY created_at, publication_id")
    return [batch._decode(row, _PUBLICATION_JSON) for row in rows]


def _date_is_valid(value):
    if isinstance(value, str):
        try:
            return date.fromisoformat(value).isoformat() == value
        except ValueError:
            pass
    return False


def _scope(current):
    spec = current["target_scope"]
    if not isinstance(spec, dict):
        return None
    if current["task_type"] == "snapshot" and set(spec) == {"snapshot_date"}:
        day = spec["snapshot_date"]
        if _date_is_valid(day) and current["snapshot_date"] == day:
            return ("snapshot", (day,))
    if current["task_type"] == "board" and set(spec) == {"board_types"}:
        boards = spec["board_types"]
        if (isinstance(boards, list) and boards and
            all(isinstance(b, str) and b.strip() and b == b.strip() for b in boards)
            and len(set(boards)) == len(boards)):
            return ("board", tuple(sorted(boards)))
    return None


def _empty_scope_proven(current, completeness, partition, singleton):
    specs = {spec["source_key"]: spec for spec in current["source_manifest"]["sources"]}
    for source in completeness["required_sources"]:
        spec = specs[source["source_key"]]
        mapped = spec.get("partition", partition if singleton else None)
        evidence = spec.get("completion_evidence")
        if (mapped == partition and source["status"] == "COMPLETE" and source["expected_count"] == 0
                and isinstance(evidence, dict) and evidence.get("item_keys") == []):
            return True
    return False


def _validation(conn, batch_id, allow_empty, *, prepare_id=None, retry=False):
    current = batch.get_batch(conn, batch_id)
    result = {"passed": False, "errors": [], "warnings": [], "candidate_hash": None,
              "input_hash": None, "target_scope": None}
    errors = result["errors"]
    if current is None:
        errors.append("batch_not_found")
        return result
    result["target_scope"] = current["target_scope"]
    if current["batch_status"] != "PASSED":
        errors.append("batch_not_passed")
    prior = get_publication(conn, batch_id)
    if prior is not None:
        can_prepare = prior["publication_id"] == prepare_id and prior["publication_status"] == "PREPARING"
        can_retry = retry and not prior["published_at"] and prior["publication_status"] in {"PREPARING", "FAILED"}
        if not can_prepare and not can_retry:
            errors.append("publication_exists")
    scope = _scope(current)
    if scope is None:
        errors.append("invalid_target_scope")
    if errors:
        return result

    saved = current["quality_result"]
    if not isinstance(saved, dict) or saved.get("passed") is not True or saved.get("status") != "PASSED":
        errors.append("missing_gate_receipt")
        return result
    try:
        fresh = staging.inspect_batch_gate(conn, batch_id, strict=saved.get("strict") is True)
    except (TypeError, ValueError, KeyError):
        errors.append("invalid_gate_evidence")
        return result
    result.update(candidate_hash=fresh["candidate_hash"], input_hash=fresh["input_hash"])
    result["warnings"] = [
        h["rule"] for h in fresh["quality"]["results"] if h["severity"] == "WARNING"
    ] + [w["rule"] for w in fresh["optional_source_warnings"]]
    if fresh["candidate_hash"] != current["candidate_hash"] or fresh["candidate_hash"] != saved.get("candidate_hash"):
        errors.append("candidate_hash_changed")
    if fresh["input_hash"] != saved.get("input_hash"):
        errors.append("gate_inputs_changed")
    if not fresh["passed"]:
        errors.extend(fresh["reasons"])
    # Compare the assessed rule results, not the wall clock time of either check.
    for field in ("version", "quality", "completeness", "eligible_sources", "blocking_warnings"):
        if fresh[field] != saved.get(field):
            errors.append("quality_receipt_changed")
            break
    if errors:
        return result

    kind, partitions = scope
    scope_field = "snapshot_date" if kind == "snapshot" else "board_type"
    seen = set()
    scopes = {spec["source_key"]: spec.get("partition") for spec in current["source_manifest"]["sources"]}
    eligible = set(fresh["eligible_sources"])
    for staged in staging.get_staged_records(conn, batch_id):
        partition = staged["payload"][scope_field] if staged["record_kind"] == kind else None
        source = staged["source_key"]
        if (partition not in partitions or source not in eligible
                or (scopes[source] is not None and scopes[source] != partition)):
            errors.append("candidate_outside_authorized_scope")
        else:
            seen.add(partition)
    if any(value is not None and value not in partitions for value in scopes.values()):
        errors.append("source_outside_authorized_scope")
    for partition in set(partitions) - seen:
        if not allow_empty or not _empty_scope_proven(current, fresh["completeness"], partition, len(partitions) == 1):
            errors.append("unproven_or_unauthorized_empty_partition")
    result["errors"] = list(dict.fromkeys(errors))
    result["passed"] = not errors
    return result


def validate_before_publish(conn, batch_id, *, allow_empty=False, retry_failed=False):
    """Reassess candidate bytes, source tasks, quality receipt and authorized scope."""
    with batch._write(conn):
        return _validation(conn, batch_id, allow_empty, retry=retry_failed)


def _target(conn, scope, *, include_id=False):
    kind, partitions = scope
    table, field, columns = (("movies_snapshot", "snapshot_date", SNAPSHOT_COLUMNS)
                             if kind == "snapshot" else ("movies_board", "board_type", BOARD_COLUMNS))
    if include_id:
        columns = ("id", *columns)
    markers = ",".join("?" for _ in partitions)
    rows = batch._query(conn, f"""
        SELECT {','.join(columns)} FROM main.{table}
        WHERE {field} IN ({markers}) ORDER BY {field}, movie_id
    """, partitions)
    return [dict(row) for row in rows]


def _formal_schema(conn, kind):
    audit = Audit("publication", staging._now())
    objects = dict(conn.execute("SELECT name,type FROM main.sqlite_master"))
    table = "movies_snapshot" if kind == "snapshot" else "movies_board"
    _structure(conn, audit, table, objects)
    if kind == "snapshot":
        _structure(conn, audit, "movies_latest", objects)
    if audit.report()["summary"]["error_count"]:
        raise PublicationError("Formal SQLite table, view, or constraints are incompatible")


def _valid_detail(field, value):
    if field == "score":
        return type(value) in (int, float) and 0 < value <= 10
    if field in ("duration", "score_count"):
        return type(value) is int and value > 0
    if field == "release_date":
        return _date_is_valid(value)
    return isinstance(value, str) and bool(value.strip())


def _preserve_board_details(conn, payloads):
    conflicts = []
    related = {}
    fields = tuple(sorted(staging.BOARD_DETAIL_FIELDS))
    for payload in payloads:
        movie_id, board_type = payload["movie_id"], payload["board_type"]
        if movie_id not in related:
            related[movie_id] = batch._query(conn, f"""
                SELECT board_type,{','.join(fields)} FROM main.movies_board WHERE movie_id=? ORDER BY board_type
            """, (movie_id,)).fetchall()
        for field in fields:
            old = {row["board_type"]: row[field] for row in related[movie_id] if _valid_detail(field, row[field])}
            unique = set(old.values())
            if len(unique) > 1:
                conflicts.append({"movie_id": movie_id, "target_board_type": board_type,
                                  "field": field, "prior_values": old})
            if _valid_detail(field, payload.get(field)):
                continue
            if board_type in old:
                payload[field] = old[board_type]
            elif len(unique) == 1 and field not in ("score", "score_count"):
                payload[field] = next(iter(unique))
    return conflicts


def _replace_scope(conn, scope, payloads):
    kind, partitions = scope
    table, field, columns = (("movies_snapshot", "snapshot_date", SNAPSHOT_COLUMNS)
                             if kind == "snapshot" else ("movies_board", "board_type", BOARD_COLUMNS))
    markers = ",".join("?" for _ in partitions)
    conn.execute(f"DELETE FROM main.{table} WHERE {field} IN ({markers})", partitions)
    placeholders = ",".join("?" for _ in columns)
    conn.executemany(f"INSERT INTO main.{table} ({','.join(columns)}) VALUES ({placeholders})",
                     [tuple(p.get(column) for column in columns) for p in payloads])


def _verify_written(conn, scope, payloads):
    kind, _ = scope
    columns = SNAPSHOT_COLUMNS if kind == "snapshot" else BOARD_COLUMNS
    rows = _target(conn, scope)
    expected = [{field: row.get(field) for field in columns} for row in payloads]
    # Numeric equality allows SQLite REAL columns to round-trip integer JSON values as floats.
    key = "snapshot_date" if kind == "snapshot" else "board_type"
    if sorted(expected, key=lambda row: (row[key], row["movie_id"])) != rows:
        raise PublicationError("Written rows differ from the authorized candidate")
    checks = validate_candidate_rows(kind, rows)
    if checks["summary"]["error_count"]:
        raise PublicationError("Published rows fail post-write quality validation")
    if kind == "snapshot":
        fields = ",".join(SNAPSHOT_COLUMNS)
        latest = batch._query(conn, f"SELECT {fields} FROM main.movies_latest ORDER BY movie_id").fetchall()
        expected_latest = batch._query(conn, f"""
            SELECT {fields} FROM main.movies_snapshot
            WHERE snapshot_date=(SELECT MAX(snapshot_date) FROM main.movies_snapshot) ORDER BY movie_id
        """).fetchall()
        if latest != expected_latest:
            raise PublicationError("Latest view no longer matches the latest committed-format snapshot")
    if [x[0] for x in conn.execute("PRAGMA main.quick_check")] != ["ok"]:
        raise PublicationError("SQLite post-write integrity check failed")
    return rows


def _response(record, outcome):
    return {**record, "outcome": outcome}


def _require_result(result):
    if not result["passed"]:
        raise PublicationError("Publish validation failed: " + ", ".join(result["errors"]))


def _prepare(conn, batch_id, root, allow_empty, retry_failed):
    prior = get_publication(conn, batch_id)
    if prior is not None and prior["published_at"]:
        return prior, "ALREADY_COMPLETE" if prior["publication_status"] == "COMPLETE" else "EXPORT_PENDING"
    if prior is not None and not retry_failed:
        return prior, "RETRY_CONFIRMATION_REQUIRED"
    accepted = _validation(conn, batch_id, allow_empty, retry=retry_failed)
    _require_result(accepted)
    scope = _scope(batch.get_batch(conn, batch_id))
    _formal_schema(conn, scope[0])
    base_hash = _digest(_target(conn, scope, include_id=True))
    now = batch._now()
    if prior is None:
        conn.execute("""
            INSERT INTO main.publication_records (
                publication_id,batch_id,publication_status,target_scope,candidate_hash,input_hash,
                base_hash,export_root,created_at,updated_at
            ) VALUES (?,?,'PREPARING',?,?,?,?,?,?,?)
        """, (uuid.uuid4().hex, batch_id, _json(accepted["target_scope"]), accepted["candidate_hash"],
              accepted["input_hash"], base_hash, str(root), now, now))
    else:
        if prior["export_root"] != str(root):
            raise PublicationError("Retry must use the original export root")
        # Do not refresh the base after a competing publication has changed it.
        if (prior["target_scope"] != accepted["target_scope"] or prior["base_hash"] != base_hash
                or prior["candidate_hash"] != accepted["candidate_hash"] or prior["input_hash"] != accepted["input_hash"]):
            raise PublicationError("Retry no longer matches the prepared scope and inputs")
        conn.execute("""
            UPDATE main.publication_records SET publication_status='PREPARING',error_message=NULL,updated_at=?
            WHERE batch_id=?
        """, (now, batch_id))
    return get_publication(conn, batch_id), None


def _commit_publication(conn, prepared, allow_empty):
    batch_id = prepared["batch_id"]
    current = get_publication(conn, batch_id)
    if current["published_at"]:
        return False
    accepted = _validation(conn, batch_id, allow_empty, prepare_id=prepared["publication_id"])
    _require_result(accepted)
    if any(accepted[f] != prepared[f] for f in ("target_scope", "candidate_hash", "input_hash")):
        raise PublicationError("Prepared inputs changed before the write transaction")
    scope = _scope(batch.get_batch(conn, batch_id))
    if _digest(_target(conn, scope, include_id=True)) != prepared["base_hash"]:
        raise PublicationError("A different writer changed the authorized partition")
    payloads = [row["payload"] for row in staging.get_staged_records(conn, batch_id)]
    conflicts = _preserve_board_details(conn, payloads) if scope[0] == "board" else []
    _replace_scope(conn, scope, payloads)
    written = _verify_written(conn, scope, payloads)
    now = batch._now()
    # Record the exact SQL readback in the same commit. Recovery remains valid
    # even after a later publication replaces the same partition.
    batch.update_batch_status(conn, batch_id, "PUBLISHED", _publication=batch._PUBLICATION_COMMIT)
    updated = conn.execute("""
        UPDATE main.publication_records SET
            publication_status='DB_COMMITTED', published_at=?, updated_at=?,
            commit_order=(SELECT COALESCE(MAX(commit_order),0)+1 FROM main.publication_records),
            export_payload=?, export_payload_hash=?, detail_conflicts=?
        WHERE batch_id=? AND publication_status='PREPARING'
    """, (now, now, _json(written), _digest(written), _json(conflicts), batch_id))
    if updated.rowcount != 1:
        raise PublicationError("Publication preparation state changed")
    return True


def publish_batch(conn, batch_id, export_root, *, allow_empty=False, retry_failed=False, export=True):
    """Commit one assessed scope, optionally exporting after commit.

    Inside caller-owned transactions returns DB_COMMITTED without touching
    files; the caller must commit, then call recover_publication.
    """
    root = Path(export_root).resolve()
    caller_transaction = conn.in_transaction
    with batch._write(conn):
        prepared, outcome = _prepare(conn, batch_id, root, allow_empty, retry_failed)
    if outcome is not None:
        return _response(prepared, outcome)
    try:
        with batch._write(conn):
            committed = _commit_publication(conn, prepared, allow_empty)
    except Exception as exc:
        with batch._write(conn):
            conn.execute("""
                UPDATE main.publication_records SET publication_status='FAILED',error_message=?,updated_at=?
                WHERE batch_id=? AND publication_status='PREPARING' AND published_at IS NULL
            """, (str(exc), batch._now(), batch_id))
        raise PublicationError(f"Database publication rolled back: {exc}") from exc
    if not committed or caller_transaction or not export:
        return _response(get_publication(conn, batch_id), "EXPORT_PENDING")
    return recover_publication(conn, batch_id, root)


def _csv_bytes(rows, columns):
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=columns, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return stream.getvalue().encode("utf-8-sig")


def _version_name(record):
    key = record["batch_id"]
    if uuid.UUID(key).hex != key:
        raise PublicationError("Invalid batch identifier for an export path")
    return f"batch_{key}"


def _version_data(record):
    snapshot_date = record["target_scope"].get("snapshot_date")
    columns = EXPORT_FIELDS if snapshot_date is not None else BOARD_COLUMNS
    rows = record["export_payload"]
    if not isinstance(rows, list) or _digest(rows) != record["export_payload_hash"]:
        raise PublicationError("Committed database export payload hash does not match")
    rows = [{field: row[field] for field in columns} for row in rows]
    csv_data, json_data = _csv_bytes(rows, columns), _json_bytes(rows)
    manifest = {
        "batch_id": record["batch_id"], "publication_id": record["publication_id"],
        "snapshot_date": snapshot_date, "target_scope": record["target_scope"],
        "exported_at": record["exported_at"], "database_candidate_hash": record["candidate_hash"],
        "csv_sha256": _sha(csv_data), "json_sha256": _sha(json_data),
        "row_count": len(rows), "export_schema_version": 1,
        "commit_order": record["commit_order"], "export_payload_sha256": record["export_payload_hash"],
    }
    return dict(zip(_VERSION_FILES, (csv_data, json_data, _json_bytes(manifest))))


def _verify_version(directory, expected):
    if directory.is_symlink() or not directory.is_dir():
        raise PublicationError("Export version is not a regular directory")
    for name, content in expected.items():
        path = directory / name
        if path.is_symlink() or not path.is_file() or path.read_bytes() != content:
            raise PublicationError(f"Existing export version hash mismatch: {name}")


def _write_file(path, content):
    with path.open("xb") as file:
        file.write(content)
        file.flush()
        os.fsync(file.fileno())


def _install_version(root, version, files):
    path = root / version
    if path.exists() or path.is_symlink():
        _verify_version(path, files)
        return
    with tempfile.TemporaryDirectory(prefix=".publication-", dir=root) as temp:
        ready = Path(temp) / "ready"
        ready.mkdir()
        for name, content in files.items():
            _write_file(ready / name, content)
        _verify_version(ready, files)
        # The temporary tree and final version are on the same filesystem.
        os.rename(ready, path)


def _update_current(root, pointer):
    with tempfile.TemporaryDirectory(prefix=".current-", dir=root) as temp:
        candidate = Path(temp) / "current.json"
        _write_file(candidate, _json_bytes(pointer))
        os.replace(candidate, root / "current.json")


def _pointer(record, version, manifest_hash):
    return {"batch_id": record["batch_id"], "publication_id": record["publication_id"],
            "commit_order": record["commit_order"], "version": version, "manifest_sha256": manifest_hash}


def _promote_current(conn, root, pointer):
    path = root / "current.json"
    if path.is_symlink():
        raise PublicationError("current.json must not be a symlink")
    if path.exists():
        old = json.loads(path.read_bytes())
        if not isinstance(old, dict) or not isinstance(old.get("batch_id"), str):
            raise PublicationError("Invalid current export pointer")
        current = get_publication(conn, old["batch_id"])
        if current is None or current["export_root"] != str(root) or not current["published_at"]:
            raise PublicationError("Current export belongs to a different publication database")
        version = _version_name(current)
        files = _version_data(current)
        if old != _pointer(current, version, _sha(files["manifest.json"])):
            raise PublicationError("Current export manifest pointer hash mismatch")
        _verify_version(root / version, files)
        if current["commit_order"] >= pointer["commit_order"]:
            return
    _update_current(root, pointer)


def recover_publication(conn, batch_id, export_root):
    """Recover only the immutable export from an already committed publication."""
    if conn.in_transaction:
        raise PublicationError("Commit the caller-owned transaction before exporting")
    root = Path(export_root).resolve()
    with batch._write(conn):
        record = get_publication(conn, batch_id)
        if record is None or not record["published_at"]:
            raise PublicationError("Publication has no committed database changes")
        if record["export_root"] != str(root):
            raise PublicationError("Recovery must use the original export root")
        if batch._require_batch(conn, batch_id)["batch_status"] != "PUBLISHED":
            raise PublicationError("Committed publication is missing its published batch state")
        if record["publication_status"] == "COMPLETE":
            return _response(record, "ALREADY_COMPLETE")
        if record["publication_status"] not in ("DB_COMMITTED", "EXPORTING"):
            raise PublicationError("Publication is not in a recoverable export state")
        now = batch._now()
        conn.execute("""
            UPDATE main.publication_records SET publication_status='EXPORTING', updated_at=?,
                exported_at=COALESCE(exported_at,?) WHERE batch_id=?
        """, (now, now, batch_id))
    try:
        # Serialize version/pointer work with other publishers using this DB.
        with batch._write(conn):
            record = get_publication(conn, batch_id)
            if record["publication_status"] == "COMPLETE":
                return _response(record, "ALREADY_COMPLETE")
            version = _version_name(record)
            files = _version_data(record)
            root.mkdir(parents=True, exist_ok=True)
            _install_version(root, version, files)
            manifest_hash = _sha(files["manifest.json"])
            _promote_current(conn, root, _pointer(record, version, manifest_hash))
            conn.execute("""
                UPDATE main.publication_records SET publication_status='COMPLETE', export_path=?,
                    manifest_hash=?, error_message=NULL, updated_at=? WHERE batch_id=?
            """, (version, manifest_hash, batch._now(), batch_id))
            return _response(get_publication(conn, batch_id), "COMPLETE")
    except Exception as exc:
        with batch._write(conn):
            conn.execute("""
                UPDATE main.publication_records SET publication_status='DB_COMMITTED',error_message=?,updated_at=?
                WHERE batch_id=? AND publication_status='EXPORTING'
            """, (str(exc), batch._now(), batch_id))
        raise PublicationError(f"Database is committed; export recovery required: {exc}") from exc
