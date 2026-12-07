"""
分析层 —— analysis.py

和旧版 analysis.py 的区别：
  1. 旧版 `from db import get_all_movies, get_top_movies, ...` —— 那四个函数根本不存在，
     文件一 import 就 ImportError。现在直接读 v2/data/maoyan.db。
  2. 旧版全程用 df['name']，而爬虫产出的是 title；旧版票房字段叫 box_income，
     还是文字类型。现在字段名和 storage.py 里的表结构完全对齐。
  3. 旧版只有"统计 + 排序"，没有派生指标。这里多算三个真正有解释力的东西：
        daily_box        日均票房 = 累计票房 / 已上映天数（抹平上映天数的差异）
        first_week_ratio 首周票房占累计的比例（越低说明后劲越足）
        want_box_corr    想看人数与票房的相关系数（想看能不能预测票房）

为什么不在这里写 SQL 字符串到处飞？
  指标算在 Python 里，SQL 只管取数——这样换 MySQL 还是 SQLite，指标代码一行都不用改。
"""

from __future__ import annotations

import contextlib
import sqlite3
import warnings
from datetime import date

import pandas as pd

from config import DATA_DIR, DB_BACKEND

DB_PATH = DATA_DIR / "maoyan.db"

# 数据从哪儿读？
#   sqlite（默认）→ v2/data/maoyan.db，零配置
#   mysql          → MAOYAN_DB_NAME 指定的库，跟 run.py 入库用同一个
# 切换方式：.env 里写 MAOYAN_DB_BACKEND=mysql，或者命令行前加环境变量。
# 为什么默认不是 mysql？MySQL 服务不一定每次开机自启，它挂了会连带着让
# 出图也失败，而 SQLite 一个文件永远在。要交作业需要演示数据库时再切过去。
BACKEND = DB_BACKEND


def connect():
    """返回一个能执行 SQL 的连接，SQLite 和 MySQL 都能用（pandas 两者都支持）。"""
    if BACKEND in ("mysql", "pymysql"):
        # 复用 storage 里的连接逻辑：库不存在时它会自动 CREATE DATABASE
        from storage import _connect as mysql_connect
        return mysql_connect()

    if not DB_PATH.exists():
        raise FileNotFoundError(f"找不到 {DB_PATH}，先执行 python run.py --sqlite")
    return sqlite3.connect(DB_PATH)


@contextlib.contextmanager
def _read_conn():
    """
    为什么不用 `with connect() as conn`？
    两者语义不同：sqlite3 的 with 只管事务、不关连接；
    pymysql 的 with 在退出时会 commit/rollback 并关闭连接。
    写一个统一的上下文管理器，读数据的代码就不用关心后端是谁。
    """
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


# ============================================================
# 一、取数
# ============================================================
def _query(sql: str) -> pd.DataFrame:
    """
    跑一条查询，返回 DataFrame。

    pandas 对 pymysql 这种"裸 DBAPI2 连接"会打一条 UserWarning：
    "pandas only supports SQLAlchemy connectable ... Other DBAPI2 objects are not tested"。
    实测读写都正常，只是它没做过正式测试。这条警告每次出图都刷两屏，
    淹没了真正的信息，所以在这一小段里静音——不是忽略问题，是它已经被验证过了。
    """
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="pandas only supports SQLAlchemy")
        with _read_conn() as conn:
            return pd.read_sql_query(sql, conn)


def load_latest() -> pd.DataFrame:
    """最新快照：每部电影一行。分析日常只用这个。"""
    return _derive(_query("SELECT * FROM movies_latest"))


def load_history() -> pd.DataFrame:
    """全部历史快照：同一部电影每天一行，用于算日环比。"""
    return _derive(_query(
        "SELECT * FROM movies_snapshot ORDER BY snapshot_date, movie_id"
    ))


def _derive(df: pd.DataFrame) -> pd.DataFrame:
    """在原始列的基础上，补几个派生指标。"""
    if df.empty:
        return df

    df["release_date"] = pd.to_datetime(df["release_date"], errors="coerce")
    df["snapshot_date"] = pd.to_datetime(df["snapshot_date"], errors="coerce")

    # 上映天数：还没上映的记 0（后面除法统一用 clip(lower=1) 兜住）
    today = pd.Timestamp(date.today())
    days = (today - df["release_date"]).dt.days
    df["days_since_release"] = days.fillna(0).clip(lower=0).astype(int)

    # 日均票房：把"上映 40 天的 7 亿"和"上映 3 天的 7 亿"拉到同一把尺子上
    # 当天才上映（0 天）算不出"日均"，记 NaN 而不是拿总票房冒充
    days = df["days_since_release"]
    df["daily_box"] = (df["box_office"] / days.where(days > 0)).astype(float)

    # 首周占比：票房衰减速度。1.0 表示全部票房都在首周，接近 0.3 说明长尾很足
    df["first_week_ratio"] = df["box_first_week"] / df["box_office"]

    return df


# ============================================================
# 二、指标
# ============================================================
def overview(df: pd.DataFrame) -> dict:
    """一眼能看懂的总体盘子"""
    scored = df[df["score"] > 0]
    return {
        "影片数": len(df),
        "有评分的": len(scored),
        "平均分": round(scored["score"].mean(), 2) if len(scored) else 0,
        "总票房": df["box_office"].sum(),
        "总想看": int(df["want_count"].sum()),
        "快照日期": df["snapshot_date"].max().strftime("%Y-%m-%d")
        if df["snapshot_date"].notna().any() else "-",
    }


def top_box(df: pd.DataFrame, n: int = 10) -> pd.DataFrame:
    """票房榜。注意 WHERE box_office IS NOT NULL —— 没票房的不参与排名，
    而不是拿 0 去跟别人挤。"""
    d = df[df["box_office"].notna()].copy()
    return d.sort_values("box_office", ascending=False).head(n)


def top_want(df: pd.DataFrame, n: int = 10) -> pd.DataFrame:
    return df.sort_values("want_count", ascending=False).head(n)


def first_week(df: pd.DataFrame) -> pd.DataFrame:
    """首周票房占比，降序：越靠前越"开局即巅峰" """
    d = df[df["first_week_ratio"].notna()].copy()
    return d.sort_values("first_week_ratio", ascending=False)


def daily_box(df: pd.DataFrame) -> pd.DataFrame:
    return df[df["daily_box"].notna()].sort_values("daily_box", ascending=False)


def type_share(df: pd.DataFrame) -> pd.DataFrame:
    """
    按类型汇总。一部电影常常有 3 个类型标签（"神话,喜剧,冒险,动画"），
    所以这里把一行的标签拆开、一条记录变多条（explode）。

    代价：总票房会被重复计入。所以这张表只能看"哪类题材更赚钱"的相对关系，
    不能把"票房"这一列加起来说"总票房是多少"。
    """
    d = df.copy()
    d["film_type"] = d["film_type"].fillna("").str.split(",")
    d = d.explode("film_type")
    d["film_type"] = d["film_type"].str.strip()
    d = d[d["film_type"] != ""]
    g = (
        d.groupby("film_type")
        .agg(影片数=("movie_id", "nunique"),
             票房=("box_office", "sum"),
             想看=("want_count", "sum"),
             平均分=("score", lambda s: s[s > 0].mean()))
        .sort_values("票房", ascending=False)
    )
    return g.reset_index()


def country_share(df: pd.DataFrame) -> pd.DataFrame:
    d = df.copy()
    d["country"] = d["country"].fillna("").str.split(",")
    d = d.explode("country")
    d["country"] = d["country"].str.strip()
    d = d[d["country"] != ""]
    return (
        d.groupby("country")
        .agg(影片数=("movie_id", "nunique"), 票房=("box_office", "sum"))
        .sort_values("影片数", ascending=False)
        .reset_index()
    )


def want_box_corr(df: pd.DataFrame) -> float:
    """想看人数和票房的皮尔逊相关系数：接近 1 说明想看多的票房也高。"""
    d = df[df["box_office"].notna()]
    if len(d) < 3:
        return float("nan")
    return round(d["want_count"].corr(d["box_office"]), 3)


def daily_delta() -> pd.DataFrame:
    """
    日环比：同一部电影在两个快照之间涨了多少。

    这是"快照式存储"最直接的回报——旧的覆盖式写法里，这张表永远是空的。
    只有一天数据时返回空 DataFrame，调用方需要自己判断。
    """
    h = load_history()
    if h.empty:
        return pd.DataFrame()
    dates = sorted(h["snapshot_date"].dropna().unique())
    if len(dates) < 2:
        return pd.DataFrame()

    last, prev = dates[-1], dates[-2]
    a = h[h["snapshot_date"] == last].set_index("movie_id")
    b = h[h["snapshot_date"] == prev].set_index("movie_id")
    common = a.index.intersection(b.index)
    if len(common) == 0:
        return pd.DataFrame()

    out = pd.DataFrame({
        "title": a.loc[common, "title"],
        "想看增量": a.loc[common, "want_count"] - b.loc[common, "want_count"],
        "票房增量": a.loc[common, "box_office"] - b.loc[common, "box_office"],
        "对比区间": f"{pd.Timestamp(prev):%m-%d} → {pd.Timestamp(last):%m-%d}",
    })
    return out.sort_values("票房增量", ascending=False)


# ============================================================
# 三、命令行直接看结论
# ============================================================
def main() -> None:
    df = load_latest()
    if df.empty:
        print("数据库里没有数据，先跑 python run.py --sqlite")
        return

    # 把数据来源打在开头：SQLite 和 MySQL 都存着数据时，不标出来很容易看错
    print(f"数据源：{BACKEND}"
          + ("" if BACKEND in ("mysql", "pymysql") else f"（{DB_PATH.name}）"))

    o = overview(df)
    print("=" * 56)
    print(f"数据概览（快照 {o['快照日期']}）")
    print("=" * 56)
    print(f"  在映影片 {o['影片数']} 部，其中 {o['有评分的']} 部有评分，"
          f"平均 {o['平均分']} 分")
    print(f"  总票房 {o['总票房'] / 1e8:.2f} 亿，总想看 {o['总想看']:,} 人")

    print("\n" + "=" * 56)
    print("票房榜")
    print("=" * 56)
    for i, r in enumerate(top_box(df).itertuples(), 1):
        print(f"  {i:>2}. {r.title:<14} {r.box_office / 1e8:>6.2f} 亿"
              f"   日均 {r.daily_box / 1e4:>6.0f} 万"
              f"   上映 {r.days_since_release:>2} 天")

    print("\n" + "=" * 56)
    print("票房衰减（首周占累计比例，越高越'开局即巅峰'）")
    print("=" * 56)
    for r in first_week(df).itertuples():
        print(f"  {r.title:<14} {r.first_week_ratio * 100:>5.1f}%"
              f"   首周 {r.box_first_week / 1e8:>5.2f} 亿"
              f" / 累计 {r.box_office / 1e8:>5.2f} 亿")

    print("\n" + "=" * 56)
    print("类型票房（同一部片的多标签会重复计入，只看相对关系）")
    print("=" * 56)
    for r in type_share(df).itertuples():
        print(f"  {r.film_type:<8} {r.影片数:>2} 部   {r.票房 / 1e8:>6.2f} 亿")

    print(f"\n想看与票房的相关系数：{want_box_corr(df)}"
          f"（1.0 = 完全同步，0 = 毫无关系）")

    delta = daily_delta()
    if delta.empty:
        print("\n日环比：只有一天数据，明天再跑一次就有了。")
    else:
        print(f"\n日环比（{delta['对比区间'].iloc[0]}）")
        for r in delta.head(5).itertuples():
            print(f"  {r.title:<14} 想看 +{r.想看增量:>6}  "
                  f"票房 +{r.票房增量 / 1e4:>6.0f} 万")


if __name__ == "__main__":
    main()
