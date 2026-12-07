"""
入口 —— run.py

用法示例：
    python run.py                       抓热映，存文件 + 入库（默认 MySQL）
    python run.py --sqlite              同上，但写本地 maoyan.db（零配置）
    python run.py --limit 5             只抓前 5 部试试水
    python run.py --city 1              换成北京
    python run.py --fresh               忽略断点，全部重抓
    python run.py --no-db               只存 CSV / JSON，不碰数据库
    python run.py --no-upcoming         跳过"即将上映"（该接口当前返回空）

    python run.py --board               额外抓六个榜单（约 175 部，含经典Top100）
    python run.py --board-only          只抓榜单，不抓热映
    python run.py --board --boards 4,6  只抓指定榜单（4=经典Top100，6=想看榜）

和原版 main.py 的区别：原来三步硬串联，爬虫挂了下游照样跑，也没有办法单独执行某一步。
现在参数一给，想跑到哪一步就到哪一步。
"""

import argparse
import logging
import sys

from config import CITY_ID
from spider import crawl
from storage import save_boards, save_db, save_files, save_sqlite


def setup_logging(verbose: bool = False) -> None:
    """
    原来的 print 换成 logging，好处是：
      - 带时间戳和级别，出问题能回溯
      - 可以随时调详细程度，不用为了调试去改代码
      - 想写进文件只加一个 handler
    """
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )


def _backend(args) -> str:
    return "sqlite" if args.sqlite else "mysql"


def _run_hot(args, log) -> int:
    """热映抓取 → 存文件 → 入库。返回写入行数。"""
    rows = crawl(city_id=args.city, workers=args.workers,
                 limit=args.limit, fresh=args.fresh,
                 with_upcoming=not args.no_upcoming)

    if not rows:
        # 分两种情况，不要一律当失败：全部抓完跳过 和 真的抓不到
        log.warning("本次没有新增数据。两种可能：")
        log.warning("  1) 这些电影之前已经抓过（断点续爬跳过了）→ 加 --fresh 强制重抓")
        log.warning("  2) 接口或网络异常 → 看上面有没有 ERROR / 重试失败日志")
        return 0

    save_files(rows)

    if args.no_db:
        log.info("已跳过数据库写入")
        return len(rows)

    try:
        if args.sqlite:
            save_sqlite(rows)
        else:
            save_db(rows)
    except Exception as e:
        # 数据库挂了不该让整个程序失败——数据已经在 CSV 里了
        log.warning("写库失败：%r", e)
        log.warning("数据已保存到文件，可以先不理会数据库")
    return len(rows)


def _run_board(args, log) -> int:
    """榜单抓取 → 入库。榜单是横截面数据，不进 movies_snapshot。"""
    from board import crawl_boards

    only = None
    if args.boards:
        try:
            only = [int(x) for x in args.boards.split(",") if x.strip()]
        except ValueError:
            log.error("--boards 只能是逗号分隔的数字，例如 --boards 4,6")
            return 0

    rows = crawl_boards(only=only, workers=args.workers,
                        with_detail=not args.no_detail,
                        use_cache=args.use_cache,
                        interval=args.interval)
    if not rows:
        log.warning("榜单没有抓到数据，检查网络或榜单编号")
        return 0

    if args.no_db:
        from storage import save_board_files
        save_board_files(rows)
        log.info("已跳过数据库写入（榜单 CSV 已落盘）")
        return len(rows)

    try:
        save_boards(rows, backend=_backend(args))
    except Exception as e:
        log.warning("榜单写库失败：%r", e)
    return len(rows)


def main() -> int:
    p = argparse.ArgumentParser(description="猫眼电影数据抓取")
    p.add_argument("--city", type=int, default=CITY_ID, help="城市 ID，134=晋中")
    p.add_argument("--workers", type=int, default=4, help="并发线程数")
    p.add_argument("--limit", type=int, default=None, help="只抓前 N 部（只对热映生效）")
    p.add_argument("--fresh", action="store_true", help="忽略断点，全部重抓")
    p.add_argument("--no-db", action="store_true", help="只存文件，不写数据库")
    p.add_argument("--no-upcoming", action="store_true",
                   help="不抓即将上映（该接口当前返回空，可跳过这次请求）")
    p.add_argument("--sqlite", action="store_true",
                   help="写本地 SQLite（零配置，不需要装 MySQL）")
    p.add_argument("--board", action="store_true",
                   help="额外抓六个榜单（经典Top100 等，约 175 部）")
    p.add_argument("--board-only", action="store_true",
                   help="只抓榜单，跳过热映")
    p.add_argument("--boards", type=str, default=None,
                   help="只抓指定榜单编号，逗号分隔：4=经典Top100 6=想看榜 1=日票房 2=北美 3=想看周 7=口碑")
    p.add_argument("--no-detail", action="store_true",
                   help="榜单只解析卡片，不抓详情（限流时用这个）")
    p.add_argument("--use-cache", action="store_true",
                   help="榜单页面优先读本地缓存，不重新请求")
    p.add_argument("--interval", type=float, default=1.2,
                   help="榜单详情抓取的请求间隔（秒），默认 1.2；被限流时调到 2.5 以上")
    p.add_argument("--viz", action="store_true",
                   help="顺便出图并生成 report.html")
    p.add_argument("-v", "--verbose", action="store_true", help="输出调试日志")
    args = p.parse_args()

    setup_logging(args.verbose)
    log = logging.getLogger("run")

    if not args.board_only:
        _run_hot(args, log)

    if args.board or args.board_only:
        _run_board(args, log)

    if args.viz:
        # 延迟导入：没装 matplotlib 的人不带 --viz 照样能抓数据
        try:
            import viz
            viz.main()
        except ImportError as e:
            log.warning("出图失败，缺依赖：%r（pip install -r requirements.txt）", e)
        except Exception as e:
            log.warning("出图失败：%r", e)

    return 0


if __name__ == "__main__":
    sys.exit(main())
