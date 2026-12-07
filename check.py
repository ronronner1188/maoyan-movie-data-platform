"""
环境自检 —— check.py

为什么需要这个文件？
"环境配好了"这件事，靠感觉判断很容易错。真实情况往往是：脚本能跑，
但某个依赖没装（只是那条分支没走到）、Cookie 配了但过期、MySQL 开着但没有库。
这些都不会立刻报错，等到出图或换机器时才炸。

跑一遍就能看到全部状态：
    python check.py

退出码：0 全部正常，1 有需要处理的问题。
"""

from __future__ import annotations

import importlib
import os
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from config import (  # noqa: E402
    BASE_DIR,
    COOKIE,
    DATA_DIR,
    DB_BACKEND,
    DB_CONFIG,
    FETCH_UPCOMING,
    UA,
)

# 输出标记：只用 ASCII，避免某些终端把特殊符号显示成问号
OK = "[ OK ]"
FAIL = "[FAIL]"
WARN = "[WARN]"

problems: list[str] = []
warnings: list[str] = []


def say(tag: str, title: str, detail: str = "") -> None:
    print(f"  {tag}  {title:<22}{detail}")
    if tag == FAIL:
        problems.append(title)
    elif tag == WARN:
        warnings.append(title)


def section(name: str) -> None:
    print(f"\n{name}")
    print("-" * 58)


# ============================================================
# 一、Python 与依赖
# ============================================================
def check_python() -> None:
    section("运行环境")
    v = sys.version_info
    tag = OK if v >= (3, 10) else FAIL
    say(tag, "Python 版本", f"{v.major}.{v.minor}.{v.micro}"
        + ("" if tag == OK else "（需要 3.10+，代码用了新式类型注解）"))
    say(OK, "解释器路径", sys.executable)


def check_deps() -> None:
    section("依赖包")
    # matplotlib 只在出图时用，缺了不影响抓数据，所以算警告不算失败
    required = {"requests": "抓取", "pymysql": "写 MySQL"}
    optional = {"pandas": "分析", "matplotlib": "出图"}

    for name, purpose in required.items():
        try:
            mod = importlib.import_module(name)
            say(OK, name, f"{getattr(mod, '__version__', '?')}  用于{purpose}")
        except ImportError:
            say(FAIL, name, f"未安装（{purpose}需要）")

    for name, purpose in optional.items():
        try:
            mod = importlib.import_module(name)
            say(OK, name, f"{getattr(mod, '__version__', '?')}  用于{purpose}")
        except ImportError:
            say(WARN, name, f"未安装（{purpose}需要，不影响抓数据）")


# ============================================================
# 二、配置
# ============================================================
def check_config() -> None:
    section("配置")
    env_file = BASE_DIR / ".env"
    say(OK if env_file.exists() else WARN, ".env 文件",
        str(env_file.name) if env_file.exists() else "不存在，将只用默认值")

    if not COOKIE:
        say(WARN, "Cookie", "未配置（匿名也能抓热映，但接口可能返回不全）")
        return

    # 检查是否含登录态：真正的登录凭证是 token / user，其余是设备号和统计埋点
    has_login = ("token=" in COOKIE) or ("user=" in COOKIE)
    segs = COOKIE.count(";") + 1
    if has_login:
        say(OK, "Cookie", f"{len(COOKIE)} 字符 / {segs} 段，含登录凭证")
    else:
        say(WARN, "Cookie", f"{len(COOKIE)} 字符 / {segs} 段，仅设备指纹（未登录）")

    say(OK, "User-Agent", f"{UA[:42]}...")
    say(OK if FETCH_UPCOMING else WARN, "即将上映",
        "开启（接口当前返回空）" if FETCH_UPCOMING else "已关闭（--no-upcoming 或环境变量）")


# ============================================================
# 三、中文字体（出图必需，否则中文全是方框）
# ============================================================
def check_font() -> None:
    section("中文字体")
    fonts_dir = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
    candidates = ["msyh.ttc", "msyhbd.ttc", "simhei.ttf", "simsun.ttc"]
    found = [f for f in candidates if (fonts_dir / f).exists()]
    say(OK if found else FAIL, "可用字体",
        ", ".join(found) if found else "未找到中文字体，图表中文会变方框")


# ============================================================
# 四、SQLite
# ============================================================
def _sqlite_stats() -> tuple[int, int] | None:
    db = DATA_DIR / "maoyan.db"
    if not db.exists():
        return None
    try:
        conn = sqlite3.connect(db)
        try:
            rows = conn.execute("SELECT COUNT(*) FROM movies_snapshot").fetchone()[0]
            days = conn.execute(
                "SELECT COUNT(DISTINCT snapshot_date) FROM movies_snapshot"
            ).fetchone()[0]
        finally:
            conn.close()
        return rows, days
    except sqlite3.Error:
        return None


def check_sqlite() -> None:
    section("SQLite（本地文件库）")
    stats = _sqlite_stats()
    db = DATA_DIR / "maoyan.db"
    if stats is None:
        say(WARN, "maoyan.db", "不存在或无表（还没用 --sqlite 跑过）")
        return
    rows, days = stats
    size_kb = db.stat().st_size / 1024
    say(OK, "maoyan.db", f"{size_kb:.0f} KB")
    say(OK, "记录", f"{rows} 行 / {days} 天快照"
        + ("" if days >= 2 else "（需要 2 天以上才能算日环比）"))


# ============================================================
# 五、MySQL
# ============================================================
def check_mysql() -> None:
    section("MySQL")
    try:
        import pymysql
    except ImportError:
        say(FAIL, "pymysql", "未安装，跳过 MySQL 检查")
        return

    cfg = dict(DB_CONFIG)
    db = cfg.pop("database", "")
    cfg.setdefault("connect_timeout", 4)

    # 第一步：服务器能连吗
    try:
        server = pymysql.connect(**cfg)
    except Exception as e:
        say(WARN, "服务连接", f"失败：{str(e)[:60]}")
        print(f"          → 不影响用 SQLite；要用 MySQL 先把服务启动起来")
        return
    say(OK, "服务连接", f"{cfg.get('user')}@{cfg.get('host')}")

    # 第二步：库存在吗、有没有数据
    try:
        with server.cursor() as c:
            c.execute("SHOW DATABASES LIKE %s", (db,))
            exists = c.fetchone() is not None
            if not exists:
                say(WARN, f"库 {db}", "尚未创建（第一次写入时会自动建）")
                return
            c.execute(
                f"SELECT COUNT(*), COUNT(DISTINCT snapshot_date) "
                f"FROM `{db}`.movies_snapshot"
            )
            rows, days = c.fetchone()
        say(OK, f"库 {db}", f"{rows} 行 / {days} 天快照")
    except Exception as e:
        say(WARN, f"库 {db}", f"读取失败：{str(e)[:60]}")
    finally:
        server.close()


# ============================================================
# 六、产出
# ============================================================
def check_outputs() -> None:
    section("产出文件")
    csvs = sorted(DATA_DIR.glob("maoyan_*.csv"))
    say(OK if csvs else WARN, "归档 CSV", f"{len(csvs)} 个")

    latest = DATA_DIR / "latest.csv"
    if latest.exists():
        import datetime as _dt
        mtime = _dt.datetime.fromtimestamp(latest.stat().st_mtime)
        mins = (_dt.datetime.now() - mtime).total_seconds() / 60
        say(OK, "latest.csv", f"{mins:.0f} 分钟前更新")
    else:
        say(WARN, "latest.csv", "不存在")

    charts = sorted((DATA_DIR / "charts").glob("*.png"))
    say(OK if len(charts) >= 5 else WARN, "图表", f"{len(charts)} 张")

    report = BASE_DIR / "report.html"
    if report.exists():
        say(OK, "report.html", f"{report.stat().st_size / 1024:.0f} KB（图片内嵌，可单独拷走）")
    else:
        say(WARN, "report.html", "不存在，跑 viz.py 生成")


# ============================================================
# 主流程
# ============================================================
def main() -> int:
    print("=" * 58)
    print("猫眼项目 v2 环境自检")
    print(f"目录：{BASE_DIR}")
    print("=" * 58)

    check_python()
    check_deps()
    check_config()
    check_font()
    check_sqlite()
    check_mysql()
    check_outputs()

    print("\n" + "=" * 58)
    if problems:
        print(f"有 {len(problems)} 项必须处理：")
        for p in problems:
            print(f"  - {p}")
    if warnings:
        print(f"有 {len(warnings)} 项提醒（不影响主流程）：")
        for w in warnings:
            print(f"  - {w}")
    if not problems and not warnings:
        print("全部正常，可以直接跑：python run.py --fresh --no-upcoming --viz")
    elif not problems:
        print("主流程可用，可以跑：python run.py --fresh --no-upcoming --viz")

    print(f"\n当前分析数据源：{DB_BACKEND}（改 .env 里的 MAOYAN_DB_BACKEND 可切换）")
    print("=" * 58)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
