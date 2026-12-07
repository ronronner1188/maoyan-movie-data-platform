"""
存储模块 —— storage.py

和原版 db.py 的三个核心区别：

1. 单表 + 快照日期，而不是两张结构相同的表
   原版 movies_hot / movies_upcoming 结构完全一样，导致所有查询都要 UNION ALL。
   现在一张 movies_snapshot，用 category 区分，用 snapshot_date 区分"哪一天抓的"。

2. 唯一键改成 (movie_id, snapshot_date)
   同一天重跑 → 覆盖当天这一行（幂等，跑几遍都不会重复）
   隔天再跑   → 新增一行（历史留住）
   这样才能回答"这部电影上映首周评分怎么变"。

3. 票房存 DECIMAL 而不是 VARCHAR
   原版把 "9.5亿" 这种文字直接进库，ORDER BY 出来的榜单是错的。

另外 pymysql 是延迟导入的：没装数据库驱动也不影响存 CSV / JSON。
"""

import csv
import json
import logging
import sqlite3
from collections.abc import Mapping
from datetime import date, datetime

from config import DATA_DIR, DB_CONFIG

log = logging.getLogger(__name__)

# 入库字段顺序（CSV 表头也用这个）
FIELDS = [
    "movie_id", "title", "score", "film_type", "country", "release_date",
    "box_office", "box_first_week", "box_raw", "yesterday_rank",
    "want_count", "score_count", "director", "star", "duration",
    "film_url", "category",
]

DDL = """
CREATE TABLE IF NOT EXISTS movies_snapshot (
    id            BIGINT AUTO_INCREMENT PRIMARY KEY,
    movie_id      INT           NOT NULL,
    snapshot_date DATE          NOT NULL,
    title         VARCHAR(200)  NOT NULL DEFAULT '',
    score         DECIMAL(4,1)  DEFAULT 0,
    film_type     VARCHAR(200)  DEFAULT '',
    country       VARCHAR(100)  DEFAULT '',
    release_date  DATE          NULL,
    box_office    DECIMAL(18,2) NULL,
    box_first_week DECIMAL(18,2) NULL,
    box_raw       VARCHAR(200)  DEFAULT '',
    yesterday_rank INT          NULL,
    want_count    INT           DEFAULT 0,
    score_count   INT           DEFAULT 0,
    director      VARCHAR(200)  DEFAULT '',
    star          VARCHAR(500)  DEFAULT '',
    duration      INT           DEFAULT 0,
    film_url      VARCHAR(300)  DEFAULT '',
    category      VARCHAR(20)   DEFAULT '',
    crawl_time    DATETIME      DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uk_movie_date (movie_id, snapshot_date),
    KEY idx_date (snapshot_date),
    KEY idx_score (score),
    KEY idx_box (box_office)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""

# 老库升级用：新增的列在已存在的表上不会自动出现，需要 ALTER
MYSQL_ADD_COLUMNS = [
    ("box_first_week", "DECIMAL(18,2) NULL"),
    ("yesterday_rank", "INT NULL"),
    ("score_count", "INT DEFAULT 0"),
]

# 最新快照视图：分析时直接用这张，不用自己写 MAX(snapshot_date) 子查询
#
# 取的是"最新那一天抓到的全部影片"，而不是"每部片各自的最新一条"。
# 两者差别很大：后者会把已下映的片也留进来——它最后一次被抓是上周，
# 但它确实有快照，于是 permanent 地挂在"在映影片"里，越积越多。
# 按日期整体取，片单变动才能被正确反映。
VIEW_DDL = """
CREATE OR REPLACE VIEW movies_latest AS
SELECT * FROM movies_snapshot
WHERE snapshot_date = (SELECT MAX(snapshot_date) FROM movies_snapshot);
"""


# ============================================================
# 文件输出（不需要数据库也能跑）
# ============================================================
def save_files(rows: list[dict], tag: str | None = None) -> tuple[str, str]:
    """同时写一份带日期的归档文件和一份 latest 文件，返回两个路径"""
    if not rows:
        return "", ""
    stamp = tag or datetime.now().strftime("%Y%m%d_%H%M")
    csv_path = DATA_DIR / f"maoyan_{stamp}.csv"
    json_path = DATA_DIR / f"maoyan_{stamp}.json"

    # utf-8-sig 是为了让 Excel 双击打开时中文不乱码
    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)

    json_path.write_text(
        json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # 再写一份固定名字的，方便下游脚本引用
    (DATA_DIR / "latest.csv").write_text(
        csv_path.read_text(encoding="utf-8-sig"), encoding="utf-8-sig"
    )
    (DATA_DIR / "latest.json").write_text(
        json_path.read_text(encoding="utf-8"), encoding="utf-8"
    )
    log.info("已写出 %s / %s", csv_path.name, json_path.name)
    return str(csv_path), str(json_path)


# ============================================================
# 数据库输出
# ============================================================
def _connect():
    """
    延迟导入 pymysql。这样没装驱动的人也能先跑文件输出，
    而不是一 import 就 ModuleNotFoundError。

    连接分两步，原因：
    pymysql.connect(database="xxx") 在库不存在时会直接抛
    (1049, "Unknown database 'xxx'")。而手动建库这一步很容易忘，
    报错又像"连不上数据库"，很容易误判成密码错了。
    所以先连服务器（不指定库）→ CREATE DATABASE IF NOT EXISTS → 再连目标库。
    第一次跑就自动建好，不用去 Navicat 里点新建。
    """
    try:
        import pymysql
    except ImportError:
        raise RuntimeError("未安装 pymysql，请执行：pip install pymysql")

    cfg = dict(DB_CONFIG)
    db = cfg.pop("database", "maoyan_v2")

    # 库名会拼进 SQL，只允许字母数字下划线，避免奇怪的库名把语句弄坏
    if not db.replace("_", "").isalnum():
        raise ValueError(f"库名只能包含字母、数字、下划线：{db!r}")

    cfg.setdefault("connect_timeout", 5)   # 连不上时快速失败，别让人干等

    # 第一步：连服务器，确保库存在
    server = pymysql.connect(**cfg)
    try:
        with server.cursor() as c:
            c.execute(
                f"CREATE DATABASE IF NOT EXISTS `{db}` "
                f"DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci"
            )
        server.commit()
    finally:
        server.close()

    # 第二步：连到具体的库
    return pymysql.connect(database=db, **cfg)


def save_db(rows: list[dict], snapshot_date: date | None = None) -> int:
    """
    写入数据库，返回写入条数。

    用 INSERT ... ON DUPLICATE KEY UPDATE：
      唯一键是 (movie_id, snapshot_date)，所以
        同一天跑第二遍 → 更新当天那行，不会多出重复数据
        隔天跑         → 新增一行，历史保住
    """
    if not rows:
        return 0
    snap = snapshot_date or date.today()
    conn = _connect()
    try:
        with conn.cursor() as c:
            c.execute(DDL)
            # 老库补列：CREATE TABLE IF NOT EXISTS 对已存在的表不会新增字段
            for col, col_type in MYSQL_ADD_COLUMNS:
                try:
                    c.execute(f"ALTER TABLE movies_snapshot ADD COLUMN {col} {col_type}")
                except Exception:
                    pass  # 列已存在，忽略
            c.execute(VIEW_DDL)

            # 先把当天已有的记录清掉，再整批写入。
            #
            # 为什么必须这么做？唯一键是 (movie_id, snapshot_date)，它防的是
            # "同一部片重复"，但防不住"片单变了"：当天上午抓的 12 部里有 A，
            # 下午 A 下映、新上 B，两次都写进去就会变成 13 行——已下映的 A
            # 还赖在库里，movies_latest 视图也会把它算成"在映影片"，
            # 总票房、均值全部被污染。
            #
            # 语义上一部电影的"当天快照"只该有一份，所以这里覆盖而不是追加。
            # 跨天的历史完全不受影响（只删 snapshot_date 等于今天的行）。
            c.execute("DELETE FROM movies_snapshot WHERE snapshot_date = %s", (snap,))

            sql = """
            INSERT INTO movies_snapshot
                (movie_id, snapshot_date, title, score, film_type, country,
                 release_date, box_office, box_first_week, box_raw,
                 yesterday_rank, want_count, score_count, director, star,
                 duration, film_url, category)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON DUPLICATE KEY UPDATE
                title=VALUES(title), score=VALUES(score),
                film_type=VALUES(film_type), country=VALUES(country),
                release_date=VALUES(release_date), box_office=VALUES(box_office),
                box_first_week=VALUES(box_first_week), box_raw=VALUES(box_raw),
                yesterday_rank=VALUES(yesterday_rank),
                want_count=VALUES(want_count), score_count=VALUES(score_count),
                director=VALUES(director), star=VALUES(star),
                duration=VALUES(duration), film_url=VALUES(film_url),
                category=VALUES(category), crawl_time=CURRENT_TIMESTAMP
            """
            params = [
                (
                    r["movie_id"], snap, r["title"], r["score"], r["film_type"],
                    r["country"], r["release_date"] or None, r["box_office"],
                    r["box_first_week"], r["box_raw"], r["yesterday_rank"],
                    r["want_count"], r["score_count"], r["director"], r["star"],
                    r["duration"], r["film_url"], r["category"],
                )
                for r in rows
            ]
            # executemany 比循环 execute 少一个数量级的往返次数
            c.executemany(sql, params)
        conn.commit()
        log.info("入库 %d 条，快照日期 %s", len(rows), snap)
        return len(rows)
    finally:
        # 原版出错时连接不会关，跑几次就把连接数占满了
        conn.close()


# ============================================================
# SQLite 备用存储
# ============================================================
# 为什么要这个？MySQL 要单独安装、建库、配账号，初学阶段光环境就能耗掉一晚上。
# SQLite 是"一个文件就是一个数据库"，Python 自带驱动，零配置。
# 表结构和 MySQL 版完全一样，以后换成 MySQL 只需要改一个参数，SQL 不用重写。
SQLITE_DDL = """
CREATE TABLE IF NOT EXISTS movies_snapshot (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    movie_id      INTEGER NOT NULL,
    snapshot_date TEXT    NOT NULL,
    title         TEXT    DEFAULT '',
    score         REAL    DEFAULT 0,
    film_type     TEXT    DEFAULT '',
    country       TEXT    DEFAULT '',
    release_date  TEXT,
    box_office    REAL,
    box_first_week REAL,
    box_raw       TEXT    DEFAULT '',
    yesterday_rank INTEGER,
    want_count    INTEGER DEFAULT 0,
    score_count   INTEGER DEFAULT 0,
    director      TEXT    DEFAULT '',
    star          TEXT    DEFAULT '',
    duration      INTEGER DEFAULT 0,
    film_url      TEXT    DEFAULT '',
    category      TEXT    DEFAULT '',
    crawl_time    TEXT    DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(movie_id, snapshot_date)
);
"""

SQLITE_VIEW = """
CREATE VIEW movies_latest AS
SELECT * FROM movies_snapshot
WHERE snapshot_date = (SELECT MAX(snapshot_date) FROM movies_snapshot);
"""

# 老库升级：已有 maoyan.db 不会因为改了 DDL 就多出字段，需要显式 ADD COLUMN
SQLITE_ADD_COLUMNS = [
    ("box_first_week", "REAL"),
    ("yesterday_rank", "INTEGER"),
    ("score_count", "INTEGER DEFAULT 0"),
]


def save_sqlite(rows: list[dict], snapshot_date: date | None = None) -> int:
    """
    写入 v2/data/maoyan.db。

    唯一键同样是 (movie_id, snapshot_date)，行为跟 MySQL 版一致：
    同一天重跑更新，隔天重跑新增。这样你在本地就能验证"快照"到底有没有用。
    """
    import sqlite3

    if not rows:
        return 0
    snap = (snapshot_date or date.today()).isoformat()
    db_path = DATA_DIR / "maoyan.db"

    conn = sqlite3.connect(db_path)
    try:
        conn.execute(SQLITE_DDL)
        existing = {row[1] for row in conn.execute("PRAGMA table_info(movies_snapshot)")}
        for col, col_type in SQLITE_ADD_COLUMNS:
            if col not in existing:
                conn.execute(f"ALTER TABLE movies_snapshot ADD COLUMN {col} {col_type}")
                log.info("数据库补列：%s", col)
        # SQLite 不支持 CREATE OR REPLACE VIEW，而 IF NOT EXISTS 又不会更新
        # 已有视图的定义，所以先删再建，保证视图逻辑改了能生效
        conn.execute("DROP VIEW IF EXISTS movies_latest")
        conn.execute(SQLITE_VIEW)
        # 同一天重跑时覆盖而非追加，理由见 MySQL 版 save_db() 里的注释
        conn.execute("DELETE FROM movies_snapshot WHERE snapshot_date = ?", (snap,))
        sql = """
        INSERT INTO movies_snapshot
            (movie_id, snapshot_date, title, score, film_type, country,
             release_date, box_office, box_first_week, box_raw,
             yesterday_rank, want_count, score_count, director, star,
             duration, film_url, category)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(movie_id, snapshot_date) DO UPDATE SET
            title=excluded.title, score=excluded.score,
            film_type=excluded.film_type, country=excluded.country,
            release_date=excluded.release_date, box_office=excluded.box_office,
            box_first_week=excluded.box_first_week, box_raw=excluded.box_raw,
            yesterday_rank=excluded.yesterday_rank,
            want_count=excluded.want_count, score_count=excluded.score_count,
            director=excluded.director, star=excluded.star,
            duration=excluded.duration, film_url=excluded.film_url,
            category=excluded.category, crawl_time=CURRENT_TIMESTAMP
        """
        params = [
            (
                r["movie_id"], snap, r["title"], r["score"], r["film_type"],
                r["country"], r["release_date"] or None, r["box_office"],
                r["box_first_week"], r["box_raw"], r["yesterday_rank"],
                r["want_count"], r["score_count"], r["director"], r["star"],
                r["duration"], r["film_url"], r["category"],
            )
            for r in rows
        ]
        conn.executemany(sql, params)
        conn.commit()
        log.info("已写入 %s（%d 条，快照日期 %s）", db_path.name, len(rows), snap)
        return len(rows)
    finally:
        conn.close()


# ============================================================
# 榜单存储：movies_board
# ============================================================
# 为什么单独一张表，而不是塞进 movies_snapshot：
#   榜单是横截面（每天基本不变），快照是时间序列（每天变）。
#   混在一起会让"日环比"混进一堆 0 增长，也会让"当日上映数"把
#   1993 年的《霸王别姬》算进去。
#
# 唯一键是 (movie_id, board_type)，同一部片可以同时出现在经典榜和想看榜，
# 两条记录分别保留各自的排名。
BOARD_FIELDS = [
    "movie_id", "board_type", "board_name", "board_rank", "board_metric",
    "board_metric_value", "title", "score", "film_type", "country",
    "release_date", "duration", "box_office", "box_first_week", "box_raw",
    "yesterday_rank", "want_count", "score_count", "director", "star",
    "film_url", "fetch_date",
]

BOARD_DDL_MYSQL = """
CREATE TABLE IF NOT EXISTS movies_board (
    id                 BIGINT AUTO_INCREMENT PRIMARY KEY,
    movie_id           INT           NOT NULL,
    board_type         VARCHAR(30)   NOT NULL,
    board_name         VARCHAR(50)   DEFAULT '',
    board_rank         VARCHAR(10)   DEFAULT '',
    board_metric       VARCHAR(20)   DEFAULT '',
    board_metric_value DECIMAL(18,2) NULL,
    title              VARCHAR(200)  NOT NULL DEFAULT '',
    score              DECIMAL(4,1)  DEFAULT 0,
    film_type          VARCHAR(200)  DEFAULT '',
    country            VARCHAR(100)  DEFAULT '',
    release_date       DATE          NULL,
    duration           INT           DEFAULT 0,
    box_office         DECIMAL(18,2) NULL,
    box_first_week     DECIMAL(18,2) NULL,
    box_raw            VARCHAR(200)  DEFAULT '',
    yesterday_rank     INT           NULL,
    want_count         INT           DEFAULT 0,
    score_count        INT           DEFAULT 0,
    director           VARCHAR(200)  DEFAULT '',
    star               VARCHAR(500)  DEFAULT '',
    film_url           VARCHAR(300)  DEFAULT '',
    fetch_date         DATE          NULL,
    UNIQUE KEY uk_board (movie_id, board_type),
    KEY idx_board_type (board_type),
    KEY idx_board_score (score),
    KEY idx_board_box (box_office)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""

BOARD_DDL_SQLITE = """
CREATE TABLE IF NOT EXISTS movies_board (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    movie_id           INTEGER NOT NULL,
    board_type         TEXT    NOT NULL,
    board_name         TEXT    DEFAULT '',
    board_rank         TEXT    DEFAULT '',
    board_metric       TEXT    DEFAULT '',
    board_metric_value REAL,
    title              TEXT    DEFAULT '',
    score              REAL    DEFAULT 0,
    film_type          TEXT    DEFAULT '',
    country            TEXT    DEFAULT '',
    release_date       TEXT,
    duration           INTEGER DEFAULT 0,
    box_office         REAL,
    box_first_week     REAL,
    box_raw            TEXT    DEFAULT '',
    yesterday_rank     INTEGER,
    want_count         INTEGER DEFAULT 0,
    score_count        INTEGER DEFAULT 0,
    director           TEXT    DEFAULT '',
    star               TEXT    DEFAULT '',
    film_url           TEXT    DEFAULT '',
    fetch_date         TEXT,
    UNIQUE(movie_id, board_type)
);
"""

_BOARD_INSERT_COLS = (
    "movie_id, board_type, board_name, board_rank, board_metric, "
    "board_metric_value, title, score, film_type, country, release_date, "
    "duration, box_office, box_first_week, box_raw, yesterday_rank, "
    "want_count, score_count, director, star, film_url, fetch_date"
)


BOARD_DETAIL_FIELDS = (
    "title", "director", "star", "film_type", "country", "duration",
    "release_date", "score", "score_count", "film_url",
)
_DYNAMIC_DETAIL_FIELDS = frozenset({"score", "score_count"})
_POSITIVE_DETAIL_FIELDS = frozenset({"duration", "score_count"})


def _detail_value(field, value):
    if value is None:
        return None, "null_value"
    if isinstance(value, str) and not value.strip():
        return None, "empty_string" if value == "" else "whitespace_only"
    if field in _POSITIVE_DETAIL_FIELDS:
        if type(value) is not int or not 0 < value <= 2**63 - 1:
            return None, "invalid_or_placeholder_value"
    elif field == "score":
        if type(value) not in (int, float) or not 0 < value <= 10:
            return None, "invalid_or_placeholder_value"
    else:
        if not isinstance(value, str):
            return None, "invalid_value"
        value = value.strip()
        if field == "release_date":
            try:
                if date.fromisoformat(value).isoformat() != value:
                    return None, "invalid_date"
            except ValueError:
                return None, "invalid_date"
    return value, None


def _observation_time(value):
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("Detail observation timestamps must be timezone-aware datetimes")
    return value


def _board_observation_day(row):
    value = row.get("fetch_date")
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    return None


def plan_board_detail_update(row, details, *, observed_at=None, verified_baseline=None):
    """Return (changes, skip_reasons) for a single card without mutating it.

    verified_baseline is (aware datetime, mapping of verified previous values)
    for this exact board row. A date-only fetch_date cannot establish when a
    previously enriched score was observed.
    """
    if "movie_id" in details:
        claimed_id = details["movie_id"]
        if type(claimed_id) is not int or claimed_id != row["movie_id"]:
            return {}, dict.fromkeys(details, "movie_id_mismatch")
    changes = {}
    skipped = {field: "not_in_detail_allowlist" for field in details if field not in BOARD_DETAIL_FIELDS}
    card_day = _board_observation_day(row)
    for field in BOARD_DETAIL_FIELDS:
        if field not in details:
            continue
        value, reason = _detail_value(field, details[field])
        current = row.get(field)
        if reason is None and value == current:
            reason = "already_current"
        if reason is None and field in _DYNAMIC_DETAIL_FIELDS and observed_at and card_day:
            if observed_at.date() < card_day:
                reason = "older_than_board_observation"
        if reason is None and current not in (None, ""):
            missing = ((isinstance(current, str) and not current.strip())
                       or (field in _DYNAMIC_DETAIL_FIELDS | _POSITIVE_DETAIL_FIELDS and current == 0))
            if not missing:
                if field not in _DYNAMIC_DETAIL_FIELDS:
                    reason = "existing_value_preserved"
                elif verified_baseline is None or observed_at is None:
                    reason = "verified_previous_observation_required"
                else:
                    prior_at, prior_values = verified_baseline
                    if field not in prior_values or prior_values[field] != current:
                        reason = "baseline_value_mismatch"
                    elif observed_at <= prior_at:
                        reason = "not_newer_than_verified_observation"
        if reason is None:
            changes[field] = value
        else:
            skipped[field] = reason
    return changes, skipped


def update_movie_details(
    conn: sqlite3.Connection,
    movie_id: int,
    details: Mapping,
    *,
    source: str | None = None,
    observed_at: datetime | None = None,
    verified_baselines: Mapping | None = None,
) -> dict:
    """Fill permitted details on existing cards for one movie in one savepoint.

    An optional verified_baselines mapping is keyed by board_type, with values
    of (timezone-aware previous observation time, mapping of observed values).
    A named source and a newer observed_at are required to refresh an existing
    score or score_count. The caller must obtain and retain that provenance.
    """
    if type(movie_id) is not int or not 0 < movie_id <= 2**63 - 1:
        raise ValueError("movie_id must be a positive SQLite integer")
    if not isinstance(details, Mapping):
        raise TypeError("details must be a mapping")
    if observed_at is not None:
        _observation_time(observed_at)
    if verified_baselines is not None:
        if not isinstance(source, str) or not source.strip() or observed_at is None:
            raise ValueError("Verified refresh requires a named source and observed_at")
        for prior_at, values in verified_baselines.values():
            _observation_time(prior_at)
            if not isinstance(values, Mapping):
                raise TypeError("Verified baseline values must be a mapping")
    cursor = conn.cursor()
    cursor.row_factory = sqlite3.Row
    records = []
    updated_fields = set()
    conn.execute("SAVEPOINT board_detail_update")
    try:
        fields = ", ".join(BOARD_DETAIL_FIELDS)
        rows = cursor.execute(
            f"SELECT id, movie_id, board_type, fetch_date, {fields} "
            "FROM main.movies_board WHERE movie_id = ? ORDER BY id",
            (movie_id,),
        ).fetchall()
        for record in rows:
            row = dict(record)
            baseline = None if verified_baselines is None else verified_baselines.get(row["board_type"])
            changes, skipped = plan_board_detail_update(
                row, details, observed_at=observed_at, verified_baseline=baseline,
            )
            if changes:
                # Keys are emitted only by the allowlisted loop in the planner.
                assignments = ", ".join(f"{field} = ?" for field in changes)
                cursor.execute(
                    f"UPDATE main.movies_board SET {assignments} "
                    "WHERE id = ? AND movie_id = ? AND board_type = ?",
                    (*changes.values(), row["id"], movie_id, row["board_type"]),
                )
                if cursor.rowcount != 1:
                    raise RuntimeError("Board record changed while updating details")
                updated_fields.update(changes)
            records.append({"id": row["id"], "board_type": row["board_type"],
                            "updated_fields": list(changes), "skipped_fields": skipped})
        conn.execute("RELEASE SAVEPOINT board_detail_update")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK TO SAVEPOINT board_detail_update")
            conn.execute("RELEASE SAVEPOINT board_detail_update")
        raise
    return {
        "movie_id": movie_id, "source": source,
        "observed_at": None if observed_at is None else observed_at.isoformat(),
        "matched_rows": len(rows),
        "updated_rows": sum(bool(record["updated_fields"]) for record in records),
        "updated_fields": sorted(updated_fields), "records": records,
        "skipped_fields": {} if rows else dict.fromkeys(details, "movie_not_found"),
    }


def _board_params(r: dict) -> tuple:
    return (
        r["movie_id"], r["board_type"], r.get("board_name", ""),
        str(r.get("board_rank") or ""), r.get("board_metric", ""),
        r.get("board_metric_value"), r.get("title", ""),
        float(r.get("score") or 0), r.get("film_type", ""),
        r.get("country", ""), r.get("release_date") or None,
        int(r.get("duration") or 0), r.get("box_office"),
        r.get("box_first_week"), r.get("box_raw", ""),
        r.get("yesterday_rank"), int(r.get("want_count") or 0),
        int(r.get("score_count") or 0), r.get("director", ""),
        r.get("star", ""), r.get("film_url", ""),
        r.get("fetch_date") or date.today().isoformat(),
    )


def save_board_files(rows: list[dict], tag: str | None = None) -> tuple[str, str]:
    """榜单另存一份 CSV/JSON，方便直接用 Excel 打开看。"""
    if not rows:
        return "", ""
    stamp = tag or datetime.now().strftime("%Y%m%d_%H%M")
    csv_path = DATA_DIR / f"boards_{stamp}.csv"
    json_path = DATA_DIR / f"boards_{stamp}.json"

    with csv_path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=BOARD_FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)

    json_path.write_text(
        json.dumps(rows, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    log.info("榜单已写出 %s / %s", csv_path.name, json_path.name)
    return str(csv_path), str(json_path)


def save_boards(rows: list[dict], backend: str = "sqlite") -> int:
    """
    按榜单类型整体替换。

    粒度是 board_type 而不是整表：某个榜单抓失败（返回 0 条）时，
    其他榜单的旧数据不会被误删。
    """
    if not rows:
        return 0

    grouped: dict[str, list[dict]] = {}
    for r in rows:
        grouped.setdefault(r["board_type"], []).append(r)

    if backend == "mysql":
        conn = _connect()
        try:
            with conn.cursor() as c:
                c.execute(BOARD_DDL_MYSQL)
                for bt, items in grouped.items():
                    c.execute("DELETE FROM movies_board WHERE board_type = %s", (bt,))
                    ph = ",".join(["%s"] * 22)
                    c.executemany(
                        f"INSERT INTO movies_board ({_BOARD_INSERT_COLS}) VALUES ({ph})",
                        [_board_params(r) for r in items],
                    )
            conn.commit()
            log.info("榜单已写入 MySQL（%d 部，%d 个榜单）", len(rows), len(grouped))
        finally:
            conn.close()
        return len(rows)

    import sqlite3
    db_path = DATA_DIR / "maoyan.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(BOARD_DDL_SQLITE)
        for bt, items in grouped.items():
            conn.execute("DELETE FROM movies_board WHERE board_type = ?", (bt,))
            ph = ",".join(["?"] * 22)
            conn.executemany(
                f"INSERT INTO movies_board ({_BOARD_INSERT_COLS}) VALUES ({ph})",
                [_board_params(r) for r in items],
            )
        conn.commit()
        log.info("榜单已写入 %s（%d 部，%d 个榜单）",
                 db_path.name, len(rows), len(grouped))
        return len(rows)
    finally:
        conn.close()
