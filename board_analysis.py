"""
榜单分析 —— board_analysis.py

数据来源：movies_board（175 部，来自六个猫眼榜单）
对应脚本：board.py 抓取，storage.save_boards() 入库

--------------------------------------------------------------------------
先说清楚这批数据的三个边界，否则结论会站不住脚
--------------------------------------------------------------------------
1. 榜单不是全样本，是"已经被筛选过"的样本。
   经典Top100 只收高口碑片，想看榜只收近期要上映的，
   所以"平均评分 9.02"不能代表中国电影的平均水平，只能代表
   "猫眼认为值得推荐的片子"。

2. 票房字段大面积缺失，原因是猫眼只统计平台内的票房。
   《霸王别姬》(1993) 累计票房显示 5 万——1993 年不可能只有 5 万，
   因为它当年根本没在猫眼卖票。所以老片票房一律不可用于横比。

3. 类型、时长、导演需要抓详情页才有，而详情页目前被限流。
   本脚本会在缺失时自动跳过对应分析，不会拿 0 去充数。
"""
from __future__ import annotations

import logging
import sqlite3
from collections import Counter
from pathlib import Path

log = logging.getLogger(__name__)

DATA_DIR = Path(__file__).parent / "data"
DB_PATH = DATA_DIR / "maoyan.db"

BOARD_LABELS = {
    "classic100": "经典Top100",
    "word_mouth": "热映口碑榜",
    "daily_box": "每日热映票房榜",
    "na_box": "每周北美票房榜",
    "want_week": "猫眼想看周榜",
    "want_all": "猫眼想看榜",
}


def _connect():
    if not DB_PATH.exists():
        raise FileNotFoundError(f"找不到 {DB_PATH}，先跑 python run.py --board-only --sqlite")
    return sqlite3.connect(DB_PATH)


def overview(conn) -> None:
    print("=" * 62)
    print("一、样本概览")
    print("=" * 62)
    rows = conn.execute("""
        SELECT board_type, COUNT(*) n,
               SUM(CASE WHEN score > 0 THEN 1 ELSE 0 END) scored,
               ROUND(AVG(CASE WHEN score > 0 THEN score END), 2) avg_sc
        FROM movies_board GROUP BY board_type
    """).fetchall()
    print(f"{'榜单':<14}{'数量':>4}{'有评分':>7}{'平均分':>8}")
    for bt, n, scored, avg_sc in rows:
        print(f"{BOARD_LABELS.get(bt, bt):<14}{n:>4}{scored:>7}{avg_sc if avg_sc else '-':>8}")

    total = conn.execute("SELECT COUNT(*) FROM movies_board").fetchone()[0]
    uniq = conn.execute("SELECT COUNT(DISTINCT movie_id) FROM movies_board").fetchone()[0]
    print(f"\n合计 {total} 条记录，去重后 {uniq} 部影片")


def score_distribution(conn) -> None:
    print()
    print("=" * 62)
    print("二、评分分布（只统计有评分的片子）")
    print("=" * 62)
    rows = conn.execute("""
        SELECT CASE
                 WHEN score >= 9.5 THEN '9.5 以上'
                 WHEN score >= 9.0 THEN '9.0 - 9.4'
                 WHEN score >= 8.5 THEN '8.5 - 8.9'
                 WHEN score > 0    THEN '8.0 - 8.4'
               END g, COUNT(*) n
        FROM movies_board WHERE score > 0 GROUP BY g ORDER BY g DESC
    """).fetchall()
    total = sum(n for _, n in rows)
    for g, n in rows:
        bar = "#" * n
        print(f"  {g:<10}{n:>4} 部  {n / total * 100:>4.1f}%  {bar}")

    # 高分片
    print("\n  经典Top100 前 5：")
    for rank, title, sc in conn.execute("""
        SELECT board_rank, title, score FROM movies_board
        WHERE board_type = 'classic100' ORDER BY CAST(board_rank AS INTEGER) LIMIT 5
    """):
        print(f"    {rank:>3}. {title:<12}{sc:>5}")


def era_distribution(conn) -> None:
    print()
    print("=" * 62)
    print("三、上映年代分布")
    print("=" * 62)
    rows = conn.execute("""
        SELECT (CAST(substr(release_date, 1, 4) AS INT) / 10) * 10 d, COUNT(*) n
        FROM movies_board
        WHERE release_date IS NOT NULL AND release_date != ''
        GROUP BY d ORDER BY d
    """).fetchall()
    if not rows:
        print("  没有可用的上映日期")
        return
    total = sum(n for _, n in rows)
    for d, n in rows:
        print(f"  {int(d)}s  {n:>4} 部  {n / total * 100:>4.1f}%  {'#' * n}")

    recent = sum(n for d, n in rows if d >= 2010)
    print(f"\n  2010 年之后上映的占 {recent / total * 100:.0f}%。")
    print("  这不是国产片产量的真实分布，而是榜单的「当下偏好」：")
    print("  经典Top100 由用户实时投票，越近的片子越容易被记住。")


def star_frequency(conn, top: int = 10) -> None:
    print()
    print("=" * 62)
    print("四、主演出现频次")
    print("=" * 62)
    # 必须先按 movie_id 去重再统计：一部片同时上两个榜时，
    # 直接遍历 star 列会把它数两遍（实测「刘德华 5 部」里
    # 有 2 条是同一部《流浪地球3》）
    cnt: Counter[str] = Counter()
    for mid, s in conn.execute("""
        SELECT movie_id, MAX(star) FROM movies_board
        WHERE star != '' GROUP BY movie_id
    """):
        for name in (s or "").split(","):
            name = name.strip()
            if name:
                cnt[name] += 1
    if not cnt:
        print("  主演字段为空（详情未抓取）")
        return
    print(f"{'演员':<18}{'上榜次数':>6}  代表作品")
    for name, n in cnt.most_common(top):
        films = conn.execute("""
            SELECT DISTINCT title FROM movies_board WHERE star LIKE ?
            ORDER BY CAST(board_rank AS INTEGER) LIMIT 2
        """, (f"%{name}%",)).fetchall()
        sample = "、".join(f[0] for f in films)
        print(f"{name:<18}{n:>6}  {sample}")


def cross_board(conn) -> None:
    print()
    print("=" * 62)
    print("五、跨榜对比：口碑与想看是不是一回事")
    print("=" * 62)
    rows = conn.execute("""
        SELECT board_type, COUNT(*) n,
               ROUND(AVG(CASE WHEN score > 0 THEN score END), 2) avg_sc,
               ROUND(AVG(CASE WHEN board_metric = 'want' THEN board_metric_value END), 0) avg_want
        FROM movies_board
        WHERE board_type IN ('classic100', 'word_mouth', 'want_all', 'want_week')
        GROUP BY board_type
    """).fetchall()
    print(f"{'榜单':<14}{'数量':>4}{'平均分':>8}{'平均想看':>10}")
    for bt, n, avg_sc, avg_want in rows:
        print(f"{BOARD_LABELS.get(bt, bt):<14}{n:>4}"
              f"{avg_sc if avg_sc else '-':>8}"
              f"{int(avg_want) if avg_want else '-':>10}")

    # 同时上经典榜和想看榜的片子
    both = conn.execute("""
        SELECT a.title, a.score FROM movies_board a
        JOIN movies_board b ON a.movie_id = b.movie_id
        WHERE a.board_type = 'classic100' AND b.board_type IN ('want_all', 'want_week')
    """).fetchall()
    print(f"\n  同时进「经典Top100」和「想看榜」的只有 {len(both)} 部：")
    for title, sc in both:
        print(f"    {title}（{sc} 分）")
    if not both:
        print("    （空）——说明这两个榜筛的是完全不同的人群：")
        print("    经典榜收的是「已经看过并且喜欢」的，想看榜收的是「还没看就期待」的。")


def data_quality(conn) -> None:
    print()
    print("=" * 62)
    print("六、数据质量自检")
    print("=" * 62)
    total = conn.execute("SELECT COUNT(*) FROM movies_board").fetchone()[0]
    checks = [
        ("片名", "title"), ("评分", "score"), ("上映日期", "release_date"),
        ("主演", "star"), ("类型", "film_type"), ("票房", "box_office"),
        ("想看人数", "want_count"),
    ]
    for label, col in checks:
        n = conn.execute(
            f"SELECT COUNT(*) FROM movies_board WHERE {col} IS NOT NULL "
            f"AND {col} != '' AND {col} != 0"
        ).fetchone()[0]
        flag = "OK" if n / total > 0.8 else ("部分" if n > 0 else "缺失")
        print(f"  {label:<10}{n:>4}/{total}  {n / total * 100:>5.1f}%   [{flag}]")

    print("\n  票房为什么缺：猫眼只统计平台内售出的票。")
    print("  《霸王别姬》显示累计 5 万——1993 年的片子不可能只有 5 万，")
    print("  因为它当年不在猫眼卖票。所以老片票房不能横向比较。")
    print("\n  类型为什么缺：榜单卡片上没有类型，要进详情页才有。")
    print("  详情页目前被限流（返回「访问过于频繁」），冷却后重跑即可补齐。")


def main() -> None:
    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    conn = _connect()
    try:
        overview(conn)
        score_distribution(conn)
        era_distribution(conn)
        star_frequency(conn)
        cross_board(conn)
        data_quality(conn)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
