"""
榜单抓取：一次拿到上百部影片的横截面数据。

为什么不并进 spider.py / movies_snapshot？
因为榜单和热映是两种性质不同的数据：

    热映  每天变化 → 时间序列 → 用来算增长率、衰减曲线
    榜单  基本静止 → 横截面   → 用来算分布、相关性、排名

混在一张表里有两个后果：算日环比时榜单片全是 0 增长（噪音），
算"当日上映影片数"时会把十年前的片子算进去。

--------------------------------------------------------------------------
一个必须知道的坑：number 字段在不同榜单里含义不同
--------------------------------------------------------------------------
页面里每张卡片只有一个 <div class="number">，但它的语义跟着榜单变：

    board/4 经典Top100   → 9.6      评分
    board/7 热映口碑榜    → 9.6      评分
    board/1 每日热映票房榜 → 409      当日票房（万元）
    board/2 北美票房榜    → 4410     周票房（万美元）
    board/3 想看周榜      → 583740   想看人数
    board/6 想看榜        → 314413   想看人数

不区分的话，会把"想看 583740 人"存成"评分 583740 分"，
后面所有评分统计全部报废。所以每个榜单都显式声明 metric。
"""
from __future__ import annotations

import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime
from typing import NamedTuple

from config import CACHE_DIR, WORKERS
from spider import fetch, get_detail, set_interval
from storage import plan_board_detail_update

log = logging.getLogger(__name__)

BOARD_RAW_DIR = CACHE_DIR / "raw" / "board"
BOARD_RAW_DIR.mkdir(parents=True, exist_ok=True)


class BoardMeta(NamedTuple):
    key: str          # 存库用的类型标识
    name: str         # 中文名
    metric: str       # number 字段的语义：score / want / box_daily / box_weekly
    metric_label: str  # 展示用


BOARDS: dict[int, BoardMeta] = {
    4: BoardMeta("classic100", "猫眼经典Top100", "score", "评分"),
    7: BoardMeta("word_mouth", "热映口碑榜", "score", "评分"),
    1: BoardMeta("daily_box", "每日热映票房榜", "box_daily", "当日票房(万元)"),
    2: BoardMeta("na_box", "每周北美票房榜", "box_weekly", "周票房(万美元)"),
    3: BoardMeta("want_week", "猫眼想看周榜", "want", "想看人数"),
    6: BoardMeta("want_all", "猫眼想看榜", "want", "想看人数"),
}


def _clean(text: str | None) -> str:
    """去掉标签、压缩空白。榜单卡片里混着大量换行和缩进。"""
    if not text:
        return ""
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", text)).strip()


def _grab(pattern: str, block: str) -> str:
    m = re.search(pattern, block, re.S)
    return _clean(m.group(1)) if m else ""


def parse_board(board_id: int, use_cache: bool = False) -> list[dict]:
    """
    抓一个榜单页面并解析卡片。

    刻意不用 BeautifulSoup：这里只需要按固定 class 取文本，
    多一个依赖不划算（这个项目已经装了 4 个包）。

    use_cache=True 时优先读本地 HTML 缓存。这个开关很实用：
    排行榜页一天只变一次，没必要每次都请求；而且被限流时，
    有缓存就能继续把数据解析出来，不用干等。
    """
    meta = BOARDS[board_id]
    cache_file = BOARD_RAW_DIR / f"board_{board_id}.html"

    html = ""
    if use_cache and cache_file.exists():
        html = cache_file.read_text(encoding="utf-8")
        log.info("%s 使用本地缓存（%.0f KB）", meta.name, len(html) / 1024)
    else:
        r = fetch(f"https://m.maoyan.com/asgard/board/{board_id}")
        if r is None:
            if cache_file.exists():
                log.warning("%s 请求失败，回退到本地缓存", meta.name)
                html = cache_file.read_text(encoding="utf-8")
            else:
                log.error("%s 请求失败且无缓存", meta.name)
                return []
        else:
            html = r.text
            # 限流页只有 4~5KB，正常榜单页都在 35KB 以上
            if len(html) < 20000:
                if cache_file.exists():
                    log.warning("%s 疑似被限流（返回 %.0f KB），回退到缓存",
                                meta.name, len(html) / 1024)
                    html = cache_file.read_text(encoding="utf-8")
                else:
                    log.error("%s 疑似被限流（返回 %.0f KB），且无缓存",
                              meta.name, len(html) / 1024)
                    return []
            else:
                cache_file.write_text(html, encoding="utf-8")

    rows: list[dict] = []
    for block in html.split('<div class="board-card')[1:]:
        mid = re.search(r"/movie/(\d+)", block)
        if not mid:
            continue
        raw_number = _grab(r'class="number"[^>]*>(.*?)</', block)
        # 千分位逗号要先去，float("1,234") 会直接抛异常
        num = None
        if raw_number:
            try:
                num = float(raw_number.replace(",", ""))
            except ValueError:
                num = None
        rows.append({
            "movie_id": int(mid.group(1)),
            "board_type": meta.key,
            "board_name": meta.name,
            "board_rank": _grab(r'rank-number[^>]*>(.*?)</', block),
            "board_metric": meta.metric,
            "board_metric_value": num,
            # 原始文本留着，方便核对 rank 和 number 没串位
            "title": _grab(r'class="title"[^>]*>(.*?)</', block),
            "score_hint": raw_number if meta.metric == "score" else "",
            "date_hint": _grab(r'class="date"[^>]*>(.*?)</', block),
            "actors_hint": _grab(r'class="actors"[^>]*>(.*?)</', block),
        })

    log.info("%-16s %3d 部（%s）", meta.name, len(rows), meta.metric_label)
    return rows


def _normalize_card(row: dict) -> dict:
    """
    把卡片上的提示字段映射成标准字段，让记录在没抓详情时也能入库分析。

    榜单卡片本身就有片名、评分、上映日、主演——这四项已经足够做
    "评分分布""年代分布""类型偏好"这类分析。详情只负责补类型、
    导演、时长、票房、想看，属于加分项。
    """
    out = dict(row)
    out.setdefault("film_type", "")
    out.setdefault("country", "")
    out.setdefault("director", "")
    out.setdefault("duration", 0)
    out.setdefault("want_count", 0)
    out.setdefault("score_count", 0)
    out.setdefault("box_office", None)
    out.setdefault("box_first_week", None)
    out.setdefault("box_raw", "")
    out.setdefault("yesterday_rank", None)
    out["film_url"] = f"https://www.maoyan.com/films/{row['movie_id']}"

    # 评分：优先用已解析的 score，没有就用卡片上的数字
    if not out.get("score"):
        try:
            out["score"] = float(row.get("score_hint") or 0)
        except (TypeError, ValueError):
            out["score"] = 0.0

    # 上映日：卡片是 "2018-07-05" 或 "2010-07-26(美" 这种，抓出前 10 位
    if not out.get("release_date"):
        m = re.search(r"(\d{4}-\d{2}-\d{2})", row.get("date_hint") or "")
        out["release_date"] = m.group(1) if m else ""

    if not out.get("star"):
        out["star"] = row.get("actors_hint") or ""

    return out


def fetch_all_boards(only: list[int] | None = None,
                     use_cache: bool = False,
                     unique: bool = False) -> list[dict]:
    """
    按 BOARD 顺序抓全部榜单。

    unique 的语义很重要，别搞混：
      unique=False（默认）保留每个榜单的完整名单，共 190 条。
          用于入库——一部片同时上经典榜和想看榜时，两条记录各自
          保留自己的排名，这样"跨榜对比"才做得出来。
      unique=True 按 movie_id 去重，得 175 部。
          用于抓详情——同一部片没必要请求两次。
    """
    ids = only or list(BOARDS)
    all_rows: list[dict] = []
    for bid in ids:
        all_rows.extend(parse_board(bid, use_cache=use_cache))

    if unique:
        seen: dict[int, dict] = {}
        for r in all_rows:
            seen.setdefault(r["movie_id"], r)
        uniq = [_normalize_card(r) for r in seen.values()]
        log.info("榜单合计 %d 条，去重后 %d 部", len(all_rows), len(uniq))
        return uniq

    rows = [_normalize_card(r) for r in all_rows]
    distinct = len({r["movie_id"] for r in rows})
    log.info("榜单合计 %d 条，涉及 %d 部影片", len(rows), distinct)
    return rows


def enrich(rows: list[dict], workers: int = WORKERS,
           max_fail_streak: int = 5) -> list[dict]:
    """Fetch one detail per movie and fill each original card independently."""
    movie_ids = dict.fromkeys(row["movie_id"] for row in rows)
    if not movie_ids:
        return []

    details = {}
    fail_streak = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(get_detail, movie_id): movie_id for movie_id in movie_ids}
        for done, future in enumerate(as_completed(futures), 1):
            movie_id = futures[future]
            try:
                detail = future.result()
            except Exception as exc:
                log.warning("补详情失败 %s：%r", movie_id, exc)
                detail = None

            if isinstance(detail, dict) and type(detail.get("movie_id")) is int and detail["movie_id"] == movie_id:
                details[movie_id] = (detail, datetime.now().astimezone())
                fail_streak = 0
            else:
                fail_streak += 1
                if fail_streak >= max_fail_streak:
                    log.warning("连续 %d 次详情失败，保留各榜单卡片并取消待执行详情任务", fail_streak)
                    for pending in futures:
                        pending.cancel()
                    break

            if done % 20 == 0 or done == len(movie_ids):
                log.info("补详情进度 %d/%d", done, len(movie_ids))

    enriched = []
    for row in rows:
        item = details.get(row["movie_id"])
        if item is None:
            enriched.append(dict(row))
            continue
        detail, observed_at = item
        changes, _ = plan_board_detail_update(row, detail, observed_at=observed_at)
        enriched.append({**row, **changes})
    log.info("详情请求成功 %d/%d 部，保留 %d 条榜单记录", len(details), len(movie_ids), len(enriched))
    return enriched


def crawl_boards(only: list[int] | None = None,
                 workers: int = WORKERS,
                 with_detail: bool = True,
                 use_cache: bool = False,
                 interval: float = 1.2) -> list[dict]:
    """
    完整流程：榜单页面 → （可选）详情 → 带 fetch_date 的行。

    with_detail=False 只解析榜单卡片，不请求详情。适合两种情况：
      1. 只想快速看排名和评分
      2. 详情接口被限流了，先把能拿的存下来

    interval 是详情抓取的请求间隔，默认 1.2 秒。热映只抓 12 部时用
    0.35 秒就够了，但这里要打 175 次，节奏必须放宽——实测 0.35 秒
    连着打会被判定"访问过于频繁"，之后整个 asgard 路径都进不去。
    """
    rows = fetch_all_boards(only, use_cache=use_cache)
    if not rows:
        return []

    today = date.today().isoformat()
    rows = [{"fetch_date": today, **row} for row in rows]
    if with_detail:
        set_interval(interval)
        return enrich(rows, workers)
    return rows
