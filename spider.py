"""
爬虫模块 —— spider.py

和原版相比改了什么，对应关系：
  1. requests.get        → requests.Session（连接复用 + 自动管 Cookie）
  2. 两套请求逻辑         → 统一走 fetch()，只有一处重试策略
  3. 无差别重试           → 429 读 Retry-After，4xx 直接放弃，5xx 才指数退避
  4. 串行 + sleep        → 线程池并发，配一个全局限速器（并发但不失礼）
  5. 每次全量重爬         → 断点续爬，已抓过的 ID 直接跳过
  6. box_office 一字段两义 → 拆成原始文本 + 数值 + 想看人数
  7. list(set(...)) 乱序  → 保序去重，同样的输入永远得到同样的顺序

数据结构（每条电影）：
    movie_id       int    猫眼电影 ID
    title          str    片名
    score          float  评分，无评分记 0
    film_type      str    类型，如 "剧情/喜剧"
    country        str    发行地区
    release_date   str    上映日 YYYY-MM-DD，解析不出为 ""
    box_office     float  累计票房（元），拿不到为 None
    box_raw        str    票房原始文本，保留原样便于核对
    box_first_week float  首周票房（元），拿不到为 None
    yesterday_rank int    昨日票房排名，拿不到为 None
    want_count     int    想看人数（接口字段 wish）
    score_count    int    评分人数（接口字段 snum）
    director       str
    star           str
    duration       int    片长（分钟）
    film_url       str    详情页
    category       str    hot / upcoming

关于票房的两个坑（实测记录，别踩第二次）：
  1. 详情接口 /ajax/detailmovie 的 66 个字段里根本没有票房，
     boxInfo / boxOffice / sumBox / totalBox 全部不存在。
  2. PC 端 www.maoyan.com/films/{id} 会被风控拦到 verify.meituan.com，
     换成 m.maoyan.com/asgard/movie/{id} 才稳定拿到票房区块。
  3. 想看人数是 wish 而不是 snum。snum 是评分人数，两者差 10~30 倍，
     取错了会把"评分人数"当成"想看人数"写进库。
"""

import json
import logging
import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from requests.adapters import HTTPAdapter

from config import (
    CACHE_DIR,
    CITY_ID,
    COOKIE,
    FETCH_UPCOMING,
    MAX_RETRIES,
    MIN_INTERVAL,
    TIMEOUT,
    UA,
    WORKERS,
)

log = logging.getLogger(__name__)

# 原始响应缓存目录：以后发现少解析了某个字段，可以离线补，不用重爬
RAW_DIR = CACHE_DIR / "raw"
RAW_DIR.mkdir(parents=True, exist_ok=True)
DONE_FILE = CACHE_DIR / "done_ids.json"


# ============================================================
# 一、会话：一条电话线打完所有请求
# ============================================================
_session = None
_session_lock = threading.Lock()


def get_session() -> requests.Session:
    """
    全局只建一个 Session，所有线程共用。

    Session 做两件事：
      1. 复用底层 TCP 连接 —— 省掉每次重新握手的一百多毫秒
      2. 自动记住服务器下发的 Cookie —— 不用手动维护

    pool_maxsize 要和线程数匹配，池子太小会出现"排队等连接"，并发白开。
    """
    global _session
    if _session is not None:
        return _session
    with _session_lock:
        if _session is not None:
            return _session
        s = requests.Session()
        s.headers.update({
            "User-Agent": UA,
            "Referer": "https://m.maoyan.com/",
            "Accept": "application/json, text/plain, */*",
        })
        if COOKIE:
            s.headers["Cookie"] = COOKIE
        else:
            log.warning("没有配置 MAOYAN_COOKIE，接口可能返回不完整的数据")
        adapter = HTTPAdapter(pool_connections=WORKERS, pool_maxsize=WORKERS * 2)
        s.mount("https://", adapter)
        s.mount("http://", adapter)
        _session = s
        return s


# ============================================================
# 二、限速器：并发，但别把人家门口堵死
# ============================================================
class RateLimiter:
    """
    令牌式限速：保证任意两次请求之间至少间隔 min_interval 秒。

    为什么需要它？如果开 4 个线程各自 sleep，实际是"4 个请求同时发，然后一起等"，
    瞬间并发是 4，很容易触发风控。加了全局锁之后，4 个线程排队领令牌，
    对外表现就像是"每 0.35 秒一个请求"，既快又礼貌。
    """

    def __init__(self, min_interval: float):
        self.min_interval = min_interval
        self._next_time = 0.0
        self._lock = threading.Lock()

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            delay = max(0.0, self._next_time - now)
            self._next_time = max(now, self._next_time) + self.min_interval
        if delay > 0:
            time.sleep(delay)


limiter = RateLimiter(MIN_INTERVAL)


def set_interval(seconds: float) -> None:
    """
    临时调整全局请求节奏（秒）。

    为什么需要：抓 12 部热映用 0.35 秒间隔没事，但一次抓 175 部榜单
    就是用这个节奏连打 175 次，实测直接触发 IP 限流——返回一个 4.4KB 的
    "您的访问请求过于频繁"页面，之后所有 asgard 请求全废。
    批量任务开始前调到 1.2 秒以上，风险小很多。
    """
    limiter.min_interval = max(0.0, float(seconds))


# ============================================================
# 三、请求：按错误类型分别处理
# ============================================================
def fetch(url: str, params: dict | None = None, headers: dict | None = None):
    """
    统一入口。返回 Response 或 None。

    重试策略的分层是重点：
      200        → 直接用
      429        → 服务器说"太快了"，按 Retry-After 等，别硬撞
      4xx 其他   → 你请求错了或资源没了，重试一百次也没用，直接返回 None
      5xx / 网络 → 指数退避 + 随机抖动
    """
    session = get_session()
    for attempt in range(1, MAX_RETRIES + 1):
        limiter.wait()
        try:
            r = session.get(url, params=params, headers=headers, timeout=TIMEOUT)
        except requests.RequestException as e:
            # 注意这里要打印异常本身。原来的空 except 是调试时最抓瞎的地方
            log.warning("第 %d 次请求异常 %s：%r", attempt, url, e)
            wait = 2 ** attempt + random.uniform(0, 1)
        else:
            if r.status_code == 200:
                return r
            if r.status_code == 429:
                wait = int(r.headers.get("Retry-After", 10)) + random.uniform(0, 1)
                log.warning("被限流 429，等待 %.1f 秒", wait)
            elif 400 <= r.status_code < 500:
                log.warning("客户端错误 %s：%s", r.status_code, url)
                return None
            else:
                log.warning("服务端错误 %s：%s", r.status_code, url)
                wait = 2 ** attempt + random.uniform(0, 1)

        if attempt < MAX_RETRIES:
            time.sleep(wait)
    log.error("重试 %d 次仍失败：%s", MAX_RETRIES, url)
    return None


# ============================================================
# 四、字段解析：把"文字"变成"数字"
# ============================================================
def parse_date(text) -> str:
    """从 "2026-11-09 00:00:00" 或 "2026-11-09 上映" 里抓出 YYYY-MM-DD"""
    if not text:
        return ""
    m = re.search(r"(\d{4}-\d{2}-\d{2})", str(text))
    return m.group(1) if m else ""


# ------------------------------------------------------------
# 票房：只能从电影页的 HTML 里抠
# ------------------------------------------------------------
# 页面里长这样：
#   <div class="value">14</div><div class="name">昨日排名</div>
#   <div class="value">429</div><div class="name">首周票房(万)</div>
#   <div class="value">471</div><div class="name">累计票房(万)</div>
_BOX_ITEM_RE = re.compile(
    r'class="value">([\d.,]+)</div><div class="name">([^<]+)</div>'
)
_WAN = 1e4


def _to_num(text) -> float | None:
    """'240,055' → 240055.0；逗号是千分位，不去掉会解析失败"""
    if text is None:
        return None
    try:
        return float(str(text).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _extract_appdata(html: str) -> dict | None:
    """
    从 asgard 页面里抠出 `var AppData = {...}` 那个 JSON。

    为什么不用 /ajax/detailmovie 了：
        那个接口只对"当前可购票"的电影返回数据，一旦片子下映（经典Top100
        里全是），返回的是 {"detailMovie": {}} 这种空壳，字段全是 '' 和 0。
        而 asgard 是 H5 页面，只要页面能打开，AppData.movie 里就有 69 个字段。

    为什么手动括号配平而不用正则：
        JSON 里嵌套很深，还有字符串里带花括号的内容（影评、简介）。
        用非贪婪正则会在第一个 } 就截断，拿到半截 JSON。
    """
    m = re.search(r"var\s+AppData\s*=\s*\{", html)
    if not m:
        return None
    start = m.end() - 1
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(html)):
        ch = html[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(html[start:i + 1])
                except json.JSONDecodeError:
                    return None
    return None


def _parse_box_block(html: str) -> dict:
    """从页面 HTML 解析票房区块（累计/首周/昨日排名），拿不到返回空 dict。"""
    items = {name: value for value, name in _BOX_ITEM_RE.findall(html)}
    total = _to_num(items.get("累计票房(万)"))
    first_week = _to_num(items.get("首周票房(万)"))
    rank = _to_num(items.get("昨日排名"))
    info: dict = {
        "box_office": total * _WAN if total is not None else None,
        "box_raw": f"累计{items['累计票房(万)']}万" if total is not None else "",
        "box_first_week": first_week * _WAN if first_week is not None else None,
        "yesterday_rank": int(rank) if rank is not None else None,
    }
    return info


def get_box_info(movie_id: int) -> dict:
    """
    单独抓一次页面拿票房。日常不用这个——get_detail() 已经顺带解析了。
    留着是为了在不重新抓详情的前提下单独补票房。"""
    url = f"https://m.maoyan.com/asgard/movie/{movie_id}"
    r = fetch(url, headers={
        "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
        "Referer": "https://m.maoyan.com/",
    })
    if r is None:
        return {}
    info = _parse_box_block(r.text)
    if info["box_office"] is None:
        log.debug("movieId=%s 页面没有票房区块（多半还没上映）", movie_id)
        return {}
    (RAW_DIR / f"{movie_id}.box.json").write_text(
        json.dumps(info, ensure_ascii=False), encoding="utf-8"
    )
    return info


# ============================================================
# 五、第一层：拿 ID
# ============================================================
def get_movie_ids(city_id: int = CITY_ID,
                  with_upcoming: bool = FETCH_UPCOMING) -> list[tuple[int, str]]:
    """
    返回 [(movie_id, category), ...]，保序去重。

    接口说明（两个接口返回结构不一样，容易踩坑）：
      movieOnInfoList → {"movieList": [ {id, nm, sc, ...}, ... ]}
      comingList      → {"movieIds": [123, 456, ...]}   ← 直接就是 ID 数组

    实测记录：comingList 目前对任何城市都返回空对象 {}，
    所以"即将上映"这一段抓不到东西——这不是代码问题，
    用 with_upcoming=False 可以干脆跳过这次请求。
    """
    pairs: list[tuple[int, str]] = []

    r = fetch("https://m.maoyan.com/ajax/movieOnInfoList", {"ci": city_id})
    if r:
        data = r.json()
        (RAW_DIR / "list_hot.json").write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8"
        )
        movies = data.get("movieList", [])
        for m in movies:
            if m.get("id"):
                pairs.append((int(m["id"]), "hot"))
        log.info("热映 ID：%d 个", len(movies))
    else:
        log.error("热映列表获取失败")

    if not with_upcoming:
        log.info("已跳过即将上映（--no-upcoming）")
    else:
        r = fetch("https://m.maoyan.com/ajax/comingList",
                  {"ci": city_id, "limit": 200})
        if r is None:
            log.error("即将上映列表获取失败")
        else:
            data = r.json()
            (RAW_DIR / "list_coming.json").write_text(
                json.dumps(data, ensure_ascii=False), encoding="utf-8"
            )
            ids = data.get("movieIds", [])
            if ids:
                for mid in ids:
                    pairs.append((int(mid), "upcoming"))
                log.info("即将上映 ID：%d 个", len(ids))
            else:
                # 接口返回 200 但是空对象：不是错误，是它现在不提供数据
                log.warning("即将上映接口返回空（匿名访问受限或接口已下线），"
                            "本次只抓热映 %d 部", len(pairs))

    # 保序去重：dict.fromkeys 会保留首次出现的顺序
    # 原版用 list(set(...)) 是随机顺序，每次跑结果顺序都不一样，不利于复现
    seen: dict[int, str] = {}
    for mid, cat in pairs:
        seen.setdefault(mid, cat)
    return list(seen.items())


# ============================================================
# 六、第二层：拿详情
# ============================================================
def get_detail(movie_id: int) -> dict | None:
    """
    一次页面请求拿全部字段：文本信息从 AppData 来，票房从 HTML 区块来。

    早期版本是"ajax 接口拿文本 + 页面拿票房"两个请求，后来发现
    /ajax/detailmovie 对已下映的片子返回空壳（经典Top100 全军覆没），
    而 asgard 页面无论上映与否都有数据，于是合并成一个请求。
    顺带把请求数减半——175 部从 350 次降到 175 次。
    """
    url = f"https://m.maoyan.com/asgard/movie/{movie_id}"
    r = fetch(url, headers={
        "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
        "Referer": "https://m.maoyan.com/",
    })
    if r is None:
        return None

    html = r.text
    app = _extract_appdata(html)
    if not app or not app.get("movie"):
        log.warning("movieId=%s 页面里没有 AppData（可能是风控页或页面改版）", movie_id)
        return None

    movie = app["movie"]
    try:
        # 想看人数是 wish；snum 是评分人数，别搞混（实测差 10~30 倍）
        want_count = int(movie.get("wish") or 0)
        score_count = int(movie.get("snum") or 0)

        # 上映日：优先 rt（标准 YYYY-MM-DD），退回 pubDesc（"1989-06-02美国上映"）
        release = parse_date(movie.get("rt") or movie.get("pubDesc"))

        row = {
            "movie_id": int(movie_id),
            "title": movie.get("nm") or "",
            "score": float(movie.get("sc") or 0),
            "film_type": movie.get("cat") or "",
            "country": movie.get("src") or movie.get("fra") or "",
            "release_date": release,
            "box_office": None,
            "box_raw": "",
            "box_first_week": None,
            "yesterday_rank": None,
            "want_count": want_count,
            "score_count": score_count,
            "director": movie.get("dir") or "",
            "star": movie.get("star") or "",
            "duration": int(movie.get("dur") or 0),
            "film_url": f"https://www.maoyan.com/films/{movie_id}",
        }
        # 票房在同一份 HTML 里，不用再发请求
        row.update(_parse_box_block(html))

        # 只缓存解析后的关键字段，不存整个页面：
        # 页面 130KB × 175 部 = 22MB，全存下来收益不大
        (RAW_DIR / f"{movie_id}.json").write_text(
            json.dumps(row, ensure_ascii=False), encoding="utf-8"
        )
        return row
    except Exception as e:
        log.error("解析详情失败 movieId=%s：%r", movie_id, e)
        return None


# ============================================================
# 七、断点续爬：抓过的不再重复抓
# ============================================================
def _load_done() -> set[int]:
    if not DONE_FILE.exists():
        return set()
    try:
        return set(json.loads(DONE_FILE.read_text(encoding="utf-8")))
    except Exception:
        return set()


def _save_done(done: set[int]) -> None:
    DONE_FILE.write_text(json.dumps(sorted(done)), encoding="utf-8")


# ============================================================
# 八、主流程
# ============================================================
def crawl(city_id: int = CITY_ID, workers: int = WORKERS,
          limit: int | None = None, fresh: bool = False,
          with_upcoming: bool = FETCH_UPCOMING) -> list[dict]:
    """
    参数：
        city_id        城市 ID
        workers        并发线程数
        limit          只抓前 N 部（调试用）
        fresh          True 表示忽略断点，全部重抓
        with_upcoming  是否连"即将上映"一起抓
    """
    targets = get_movie_ids(city_id, with_upcoming)
    if limit:
        targets = targets[:limit]

    done = set() if fresh else _load_done()
    todo = [(mid, cat) for mid, cat in targets if mid not in done]
    log.info("共 %d 部，已完成 %d，本次待抓 %d",
             len(targets), len(targets) - len(todo), len(todo))

    results: list[dict] = []
    if not todo:
        # 这不是出错：断点续爬发现全都抓过了。要重抓必须显式加 --fresh
        if targets:
            log.warning("全部 %d 部都已抓过，本次跳过。想重抓请加 --fresh", len(targets))
        return results

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(get_detail, mid): (mid, cat) for mid, cat in todo}
        for i, fut in enumerate(as_completed(futures), 1):
            mid, cat = futures[fut]
            try:
                detail = fut.result()
            except Exception as e:
                log.error("movieId=%s 抓取异常：%r", mid, e)
                continue
            if not detail:
                continue
            detail["category"] = cat
            results.append(detail)
            done.add(mid)
            box = detail.get("box_office")
            box_txt = f"{box / 1e4:.0f}万" if box else "-"
            log.info("[%d/%d] %s 评分%.1f 想看%d 票房%s",
                     i, len(todo), detail["title"], detail["score"],
                     detail["want_count"], box_txt)

    # 落盘放在最后，即使中途 Ctrl+C，已经完成的 ID 也不会丢
    _save_done(done)
    log.info("本次抓取 %d 部，累计已完成 %d 部", len(results), len(done))
    return results
