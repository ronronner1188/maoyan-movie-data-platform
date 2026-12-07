"""
可视化 —— viz.py

旧版有两个文件（visualization.py 出 PNG、generate_html_charts.py 出 HTML），
同一套图维护两遍。这里合成一个：一次跑完，既存 PNG 也生成一份自带图的 HTML。

用法：
    python viz.py                # 读 data/maoyan.db，输出 report.html + data/charts/*.png

为什么要内嵌 base64 而不是引用图片路径？
    一张 HTML 里塞进所有图，发给别人、拷到 U 盘、传微信都不会丢图。
    代价是文件大一点（几 MB），换来的是"永远打得开"。
"""

from __future__ import annotations

import base64
import io
import logging
from datetime import datetime
from html import escape

import matplotlib

matplotlib.use("Agg")  # 没有显示器也能画图，服务器上同理

import matplotlib.pyplot as plt  # noqa: E402
import pandas as pd  # noqa: E402

import analysis  # noqa: E402
from config import DATA_DIR  # noqa: E402

log = logging.getLogger(__name__)

CHART_DIR = DATA_DIR / "charts"
REPORT_PATH = DATA_DIR.parent / "report.html"

# 中文字体：Windows 自带微软雅黑，退路是黑体。不设这一行，图上全是方框
plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "Arial Unicode MS"]
plt.rcParams["axes.unicode_minus"] = False
plt.rcParams["figure.facecolor"] = "white"
plt.rcParams["axes.facecolor"] = "white"
plt.rcParams["axes.edgecolor"] = "#DDDDDD"
plt.rcParams["axes.labelcolor"] = "#333333"
plt.rcParams["xtick.color"] = "#555555"
plt.rcParams["ytick.color"] = "#555555"
plt.rcParams["text.color"] = "#222222"

RED = "#C0392B"       # 主色（票房）
GRAY = "#8A9BA8"      # 次要数据
GRID = "#EDEDED"


# ============================================================
# 一、画图工具
# ============================================================
def _finish(ax, title: str, xlabel: str = "") -> None:
    ax.set_title(title, fontsize=14, fontweight="bold", pad=12, loc="left")
    if xlabel:
        ax.set_xlabel(xlabel, fontsize=10)
    ax.grid(axis="x", color=GRID, linewidth=1)
    ax.set_axisbelow(True)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)


def _barh(labels, values, title, xlabel, fmt, path, color=None):
    """横向条形图。横向更好读：片名长，竖着放会挤成一团。"""
    fig, ax = plt.subplots(figsize=(8.6, 0.52 * len(labels) + 1.6))
    colors = color or [RED] * len(labels)
    y = range(len(labels))[::-1]  # 第一条画在最上面
    ax.barh(list(y), values, color=colors, height=0.62)
    ax.set_yticks(list(y))
    ax.set_yticklabels(labels, fontsize=10)
    for yi, v in zip(y, values):
        ax.text(v, yi, " " + fmt(v), va="center", fontsize=9, color="#444444")
    ax.set_xlim(0, max(values) * 1.16)
    _finish(ax, title, xlabel)
    return _save(fig, path)


def _save(fig, path) -> bytes:
    buf = io.BytesIO()
    fig.tight_layout()
    fig.savefig(buf, format="png", dpi=135)
    fig.savefig(path, dpi=135)
    plt.close(fig)
    return buf.getvalue()


# ============================================================
# 二、六张图
# ============================================================
def chart_box_top(df: pd.DataFrame) -> bytes:
    d = analysis.top_box(df)
    return _barh(
        d["title"].tolist(),
        (d["box_office"] / 1e8).tolist(),
        "累计票房排行",
        "亿元",
        lambda v: f"{v:.2f} 亿",
        CHART_DIR / "01_box_top.png",
    )


def chart_want_scatter(df: pd.DataFrame) -> bytes:
    """想看人数 vs 票房：点越大评分越高，用来判断'想看'能不能预测'票房'"""
    d = df[df["box_office"].notna()].copy()
    fig, ax = plt.subplots(figsize=(8.6, 5.4))

    # 评分全为 0 时 d["score"].max() 是 0，会画出直径为 0 的点，得兜住
    smax = d["score"].max()
    sizes = (d["score"] / smax * 300 + 70) if smax > 0 else [120] * len(d)
    ax.scatter(d["want_count"], d["box_office"] / 1e8, s=sizes,
               color=RED, alpha=0.5, edgecolor="white", linewidth=1.2,
               zorder=3)

    # 只标票房前 6 的名字：剩下的小成本片挤在左下角，全标会糊成一团
    labeled = set(d.sort_values("box_office", ascending=False).head(6)["movie_id"])
    hi_x, hi_y = d["want_count"].max(), (d["box_office"] / 1e8).max()
    for r in d.itertuples():
        if r.movie_id in labeled:
            # 靠右边的点，标签移到左边，免得被裁掉
            right = r.want_count > hi_x * 0.82
            ax.annotate(r.title, (r.want_count, r.box_office / 1e8),
                        textcoords="offset points",
                        xytext=(-8, 6) if right else (8, 6),
                        ha="right" if right else "left",
                        fontsize=9, color="#444444", zorder=4)

    ax.set_xlim(-hi_x * 0.08, hi_x * 1.12)
    ax.set_ylim(-hi_y * 0.08, hi_y * 1.14)
    ax.set_xlabel("想看人数", fontsize=10)
    ax.set_ylabel("累计票房（亿元）", fontsize=10)
    ax.grid(color=GRID, linewidth=1)
    ax.set_axisbelow(True)
    ax.set_title(f"想看人数与票房的关系（相关系数 {analysis.want_box_corr(df)}）",
                 fontsize=14, fontweight="bold", pad=12, loc="left")
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    return _save(fig, CHART_DIR / "02_want_vs_box.png")


def chart_first_week(df: pd.DataFrame) -> bytes:
    d = analysis.first_week(df)
    return _barh(
        d["title"].tolist(),
        (d["first_week_ratio"] * 100).tolist(),
        "票房衰减：首周票房占累计的比例",
        "%（越高说明票房越集中在第一周）",
        lambda v: f"{v:.0f}%",
        CHART_DIR / "03_first_week.png",
        color=[RED if v >= 70 else GRAY for v in (d["first_week_ratio"] * 100)],
    )


def chart_daily_box(df: pd.DataFrame) -> bytes:
    d = analysis.daily_box(df)
    return _barh(
        [f"{t}（{n}天）" for t, n in zip(d["title"], d["days_since_release"])],
        (d["daily_box"] / 1e4).tolist(),
        "日均票房：抹平上映天数差异后谁更猛",
        "万元 / 天",
        lambda v: f"{v:,.0f} 万",
        CHART_DIR / "04_daily_box.png",
    )


def chart_type(df: pd.DataFrame) -> bytes:
    t = analysis.type_share(df).head(10)
    return _barh(
        t["film_type"].tolist(),
        (t["票房"] / 1e8).tolist(),
        "类型票房（一部片多个标签会重复计入，只看相对关系）",
        "亿元",
        lambda v: f"{v:.1f} 亿",
        CHART_DIR / "05_type.png",
        color=[RED if i < 3 else GRAY for i in range(len(t))],
    )


def chart_delta(df_delta: pd.DataFrame) -> bytes | None:
    if df_delta.empty:
        return None
    d = df_delta.head(10)
    return _barh(
        d["title"].tolist(),
        (d["票房增量"].fillna(0) / 1e4).tolist(),
        f"日环比：票房增量（{d['对比区间'].iloc[0]}）",
        "万元",
        lambda v: f"+{v:,.0f} 万",
        CHART_DIR / "06_delta.png",
    )


# ============================================================
# 三、HTML 报告
# ============================================================
def _img(png: bytes, alt: str) -> str:
    b64 = base64.b64encode(png).decode()
    return f'<img alt="{escape(alt, quote=True)}" src="data:image/png;base64,{b64}" />'


def build_report(df: pd.DataFrame, charts: list[tuple[str, bytes | None]],
                 facts: list[str]) -> str:
    o = analysis.overview(df)
    cards = []
    for title, png in charts:
        if png is None:
            continue
        cards.append(
            f'<section class="card"><h2>{escape(title)}</h2>{_img(png, title)}</section>'
        )
    facts_html = "".join(f"<li>{escape(fact)}</li>" for fact in facts)

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>猫眼热映分析报告</title>
<style>
  :root {{
    --ink: #1F2933; --muted: #6B7785; --line: #E6E6E6;
    --red: #C0392B; --bg: #F7F8FA; --paper: #FFFFFF;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; padding: 40px 20px; background: var(--bg); color: var(--ink);
    font-family: "Microsoft YaHei", "PingFang SC", system-ui, sans-serif;
    line-height: 1.7;
  }}
  .wrap {{ max-width: 960px; margin: 0 auto; }}
  header {{ margin-bottom: 28px; }}
  h1 {{ font-size: 26px; margin: 0 0 6px; letter-spacing: .5px; }}
  .sub {{ color: var(--muted); font-size: 13px; }}
  .stats {{
    display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
    gap: 12px; margin: 24px 0 8px;
  }}
  .stat {{
    background: var(--paper); border: 1px solid var(--line); border-radius: 10px;
    padding: 14px 16px;
  }}
  .stat .k {{ font-size: 12px; color: var(--muted); }}
  .stat .v {{ font-size: 22px; font-weight: 700; margin-top: 2px; }}
  .stat .v small {{ font-size: 13px; font-weight: 400; color: var(--muted); }}
  .facts {{
    background: var(--paper); border: 1px solid var(--line); border-radius: 10px;
    padding: 18px 22px 18px 40px; margin: 20px 0 28px;
  }}
  .facts li {{ margin: 6px 0; }}
  .facts li::marker {{ color: var(--red); }}
  .card {{
    background: var(--paper); border: 1px solid var(--line); border-radius: 10px;
    padding: 20px 22px 14px; margin-bottom: 20px;
  }}
  .card h2 {{
    font-size: 15px; margin: 0 0 10px; font-weight: 700;
  }}
  .card img {{ width: 100%; height: auto; display: block; }}
  footer {{
    color: var(--muted); font-size: 12px; text-align: center; margin-top: 32px;
  }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>猫眼热映电影分析</h1>
    <div class="sub">数据快照 {escape(str(o['快照日期']))} · 数据源 猫眼电影 · 由 run.py 抓取</div>
  </header>

  <div class="stats">
    <div class="stat"><div class="k">在映影片</div>
      <div class="v">{o['影片数']} <small>部</small></div></div>
    <div class="stat"><div class="k">总票房</div>
      <div class="v">{o['总票房'] / 1e8:.2f} <small>亿元</small></div></div>
    <div class="stat"><div class="k">平均评分</div>
      <div class="v">{o['平均分']} <small>分 / {o['有评分的']} 部</small></div></div>
    <div class="stat"><div class="k">总想看</div>
      <div class="v">{o['总想看']:,} <small>人</small></div></div>
  </div>

  <ul class="facts">{facts_html}</ul>

  {''.join(cards)}

  <footer>生成于 {datetime.now():%Y-%m-%d %H:%M} · v2 数据管道</footer>
</div>
</body>
</html>
"""


def _facts(df: pd.DataFrame) -> list[str]:
    """把指标翻译成一句话结论。图有人不看，字一般会瞄一眼。"""
    facts = []
    top = analysis.top_box(df, 1)
    total = df["box_office"].sum()
    if not top.empty and total:
        r = top.iloc[0]
        facts.append(
            f"票房冠军《{r['title']}》{r['box_office'] / 1e8:.2f} 亿，"
            f"占在映影片总票房的 {r['box_office'] / total * 100:.0f}%。"
        )

    fw = analysis.first_week(df)
    if not fw.empty:
        hi, lo = fw.iloc[0], fw.iloc[-1]
        facts.append(
            f"《{hi['title']}》首周就拿下累计票房的 {hi['first_week_ratio'] * 100:.0f}%，"
            f"开局即巅峰；《{lo['title']}》只有 {lo['first_week_ratio'] * 100:.0f}%，后劲最足。"
        )

    corr = analysis.want_box_corr(df)
    if corr == corr:  # NaN != NaN
        if corr > 0.7:
            tone = "想看人数基本能预测票房"
        elif corr > 0.3:
            tone = "想看人数和票房有一定正相关，但解释力有限"
        else:
            tone = "想看人数和票房几乎不相关，光看想看会误判"
        facts.append(f"想看与票房的相关系数 {corr}，{tone}。")

    d = analysis.daily_box(df)
    if not d.empty:
        r = d.iloc[0]
        facts.append(
            f"日均票房最高的是《{r['title']}》，上映 {r['days_since_release']} 天"
            f"均摊到每天 {r['daily_box'] / 1e4:,.0f} 万。"
        )
    return facts


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    CHART_DIR.mkdir(parents=True, exist_ok=True)

    df = analysis.load_latest()
    if df.empty:
        log.warning("没有数据，先跑 python run.py --sqlite")
        return

    delta = analysis.daily_delta()
    charts = [
        ("累计票房排行", chart_box_top(df)),
        ("想看人数 vs 票房", chart_want_scatter(df)),
        ("票房衰减（首周占比）", chart_first_week(df)),
        ("日均票房（抹平上映天数）", chart_daily_box(df)),
        ("类型票房分布", chart_type(df)),
        ("日环比", chart_delta(delta)),
    ]

    html = build_report(df, charts, _facts(df))
    REPORT_PATH.write_text(html, encoding="utf-8")

    n = sum(1 for _, p in charts if p)
    log.info("已生成 %d 张图 → %s", n, CHART_DIR)
    log.info("报告 → %s（%.1f MB）", REPORT_PATH, REPORT_PATH.stat().st_size / 1e6)
    if delta.empty:
        log.info("提示：只有一天快照，日环比为空。明天再跑一次 run.py 就会有。")


if __name__ == "__main__":
    main()
