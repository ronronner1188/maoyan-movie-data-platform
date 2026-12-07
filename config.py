"""
配置模块 —— config.py

为什么单独一个文件？
原来 Cookie、城市 ID、超时时间这些都散落在 spider.py 里，改一个城市要翻代码。
集中到一处之后，代码里就不会再出现"魔法数字"，也不会把凭证写进源码。

凭证怎么用？
在 v2 目录下新建一个 .env 文件（照 .env.example 复制一份），把 Cookie 填进去。
.env 不要提交到 Git，源码里永远不出现真实 Cookie。
"""

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
CACHE_DIR = BASE_DIR / ".cache"


def _load_env(path: Path = BASE_DIR / ".env") -> None:
    """
    极简的 .env 读取器。

    为什么不用 python-dotenv？为了少一个依赖。格式很简单：一行一个 KEY=VALUE，
    以 # 开头的行当作注释忽略掉。用 setdefault 是为了不覆盖系统里已有的环境变量。
    """
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_env()

# ---------- 抓取目标 ----------
# 城市 ID：134=晋中，1=北京，10=上海。也可以命令行 --city 覆盖
CITY_ID = int(os.getenv("MAOYAN_CITY_ID", "134"))

# 是否抓"即将上映"。
# 实测（2026-11）：m.maoyan.com 的 comingList / moreComingList / mostExpected
# 对任何城市都返回空，带 Cookie 也一样；api.maoyan.com 要 App 级签名。
# 所以这条链路当前拿不到数据，但代码保留——接口哪天恢复了，改回 1 就自动生效。
FETCH_UPCOMING = os.getenv("MAOYAN_FETCH_UPCOMING", "1") == "1"

# Cookie：从 .env 读。读不到就空着——没有 Cookie 也能爬到部分数据，只是接口可能返回不全
COOKIE = os.getenv("MAOYAN_COOKIE", "")

# UA：和 Cookie 的来路保持一致。原来是 Android UA 配网页端 Cookie，特征自相矛盾
UA = os.getenv(
    "MAOYAN_UA",
    "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36",
)

# ---------- 抓取节奏 ----------
TIMEOUT = 15          # 单次请求超时（秒）
MAX_RETRIES = 3       # 最多试几次
WORKERS = 4           # 并发线程数
MIN_INTERVAL = 0.35   # 全局最小请求间隔（秒），所有线程共享这个节奏

# ---------- 数据库 ----------
# 全部走环境变量，代码里不写死密码
#
# 库名为什么默认是 maoyan_v2 而不是 maoyan？
# 电脑上通常还留着上一个版本建的 maoyan 库（里面是 movies_hot / movies_upcoming
# 那套旧表结构，跟 v2 完全不兼容）。用一个新库名，两边互不干扰：
# 旧项目照旧能跑，新项目也不必去动别人的数据。
DB_CONFIG = {
    "host": os.getenv("MAOYAN_DB_HOST", "localhost"),
    "user": os.getenv("MAOYAN_DB_USER", "root"),
    "password": os.getenv("MAOYAN_DB_PASSWORD", ""),
    "database": os.getenv("MAOYAN_DB_NAME", "maoyan_v2"),
    "charset": "utf8mb4",
}

# 分析 / 出图从哪儿读数据：sqlite（默认）或 mysql
# 放在 config 里统一读，避免 analysis.py 和 check.py 各读一遍环境变量、口径不一致
DB_BACKEND = os.getenv("MAOYAN_DB_BACKEND", "sqlite").strip().lower()

# 建目录别嫌麻烦：data 存产出文件，.cache 存断点续爬的进度
DATA_DIR.mkdir(exist_ok=True)
CACHE_DIR.mkdir(exist_ok=True)
