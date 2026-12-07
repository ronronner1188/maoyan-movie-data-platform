"""
将本地 SQLite 快照同步到 MySQL。

SQLite 数据源为 data/maoyan.db。MySQL 目标从环境变量或本地 .env 读取，
可配置 MAOYAN_DB_HOST、MAOYAN_DB_USER、MAOYAN_DB_PASSWORD 和 MAOYAN_DB_NAME。
运行同步前，确保目标服务可达并为项目数据库配置所需权限。

用法：
    python sync.py                 同步全部快照
    python sync.py --since YYYY-MM-DD
                                   同步指定日期及之后的快照
    python sync.py --dry-run       预览同步范围，不写库
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from config import DATA_DIR, DB_CONFIG  # noqa: E402
from storage import save_db  # noqa: E402

DB_PATH = DATA_DIR / "maoyan.db"

# SQLite 里读出来的列顺序，转成 storage.save_db 认识的 dict
NUMERIC_INT = {"movie_id", "yesterday_rank", "want_count", "score_count", "duration"}
NUMERIC_FLOAT = {"score", "box_office", "box_first_week"}
DATE_FIELDS = {"release_date"}


def _to_date(value) -> date | None:
    """SQLite 里 release_date 存的是 '2026-11-09' 文本，MySQL 那边是 DATE 列。"""
    if value in (None, ""):
        return None
    if isinstance(value, date):
        return value
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _convert(row: sqlite3.Row) -> dict:
    """把 SQLite 的一行转成入库用的 dict，顺便把类型理顺。"""
    out: dict = {}
    for key in row.keys():
        if key in ("id", "crawl_time"):
            continue                      # 自增主键和时间戳交给数据库自己生成
        value = row[key]
        if key in NUMERIC_INT:
            out[key] = int(value) if value not in (None, "") else 0
        elif key in NUMERIC_FLOAT:
            out[key] = float(value) if value not in (None, "") else None
        elif key in DATE_FIELDS:
            out[key] = _to_date(value)
        else:
            out[key] = "" if value is None else value
    return out


def load_groups(since: date | None = None) -> dict[str, list[dict]]:
    """按快照日期分组读出 SQLite 的全部记录。"""
    if not DB_PATH.exists():
        raise FileNotFoundError(f"找不到 {DB_PATH}，先跑 python run.py --sqlite")

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        sql = "SELECT * FROM movies_snapshot"
        params: tuple = ()
        if since:
            sql += " WHERE snapshot_date >= ?"
            params = (since.isoformat(),)
        sql += " ORDER BY snapshot_date, movie_id"

        groups: dict[str, list[dict]] = {}
        for row in conn.execute(sql, params):
            snap = str(row["snapshot_date"])[:10]
            groups.setdefault(snap, []).append(_convert(row))
        return groups
    finally:
        conn.close()


def main() -> int:
    p = argparse.ArgumentParser(description="把 SQLite 快照同步到 MySQL")
    p.add_argument("--since", help="只同步这个日期之后的，格式 YYYY-MM-DD")
    p.add_argument("--dry-run", action="store_true", help="只统计，不写库")
    args = p.parse_args()

    since = _to_date(args.since) if args.since else None

    groups = load_groups(since)
    if not groups:
        print(f"SQLite 里没有{'符合条件的' if since else ''}快照，无事可做。")
        return 0

    total = sum(len(v) for v in groups.values())
    print(f"SQLite：{len(groups)} 天 / {total} 条")
    print(f"目标库：{DB_CONFIG['database']} @ {DB_CONFIG['host']}")
    print()

    if args.dry_run:
        for snap in sorted(groups):
            print(f"  {snap}  {len(groups[snap]):>3} 条（将同步）")
        print("\n--dry-run 模式，未写入任何数据。")
        return 0

    written = 0
    for snap in sorted(groups):
        rows = groups[snap]
        try:
            save_db(rows, snapshot_date=_to_date(snap))
            written += len(rows)
        except Exception as e:
            print(f"  {snap} 同步失败：{type(e).__name__}: {str(e)[:90]}")
            print("\n提示：MySQL 没启动？打开 XAMPP 控制面板点 Start 再试。")
            return 1

    print(f"\n同步完成：{written} 条写入 MySQL（幂等，重复跑不会产生重复数据）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
