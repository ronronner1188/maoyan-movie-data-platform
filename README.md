# Maoyan Movie Data Platform

猫眼电影数据管道的 Python 作品集。项目采集影片快照与榜单，保存到本地 SQLite，检查结构、字段和导出一致性，并生成静态分析报告。批次、暂存、质量门禁和事务发布是独立的工程模块，可在临时数据库中验证。

**技术栈**　Python 3.10+、Requests、SQLite、Pandas、Matplotlib、unittest。PyMySQL 用于可选的 MySQL 存储和同步。

## 实现状态

- **已实现**　Python 采集、SQLite 存储、数据质量检查、批次管理、暂存与质量门禁、SQLite 事务发布与版本化导出，以及自动化测试。
- **尚未实现**　日常采集入口自动接入完整事务发布流程、Streamlit Dashboard、正式批次运营数据接入。`run.py` 目前直接调用存储模块。发布和恢复由调用方显式执行，现有采集结果不会自动形成正式批次记录。

## 快速开始

在项目根目录使用你选定的 Python 环境。现有测试使用标准库和临时 SQLite 数据库，可离线运行。

```sh
python -B -m unittest discover -s tests -v
```

运行采集、分析或出图前，在该环境安装项目依赖。

```sh
python -m pip install -r requirements.txt
```

如需配置环境变量，复制 [.env.example](.env.example) 为本地 `.env`。Cookie 和数据库凭证只在本地填写。默认分析来源为 SQLite，可由 `MAOYAN_DB_BACKEND` 改为 MySQL。

### 本地数据和运行命令

公开仓库只交付源码、测试和文档。请自行准备兼容的 `data/maoyan.db`。质量对账还需要与最新视图对应的 `data/latest.csv` 和 `data/latest.json`。可以从你有权使用的本地数据准备这些文件，或在获准访问数据源时自行采集。

```sh
python run.py --fresh --no-upcoming --sqlite
python run.py --board-only --sqlite
```

第一条联网采集影片快照并写入 SQLite，第二条联网采集榜单并更新 SQLite。请明确保留 `--sqlite`，因为采集入口未指定该参数时使用 MySQL。读取已有数据时，使用以下命令。

```sh
python analysis.py
python board_analysis.py
python -m quality.cli
python -m quality.cli --strict
python viz.py
```

`analysis.py` 和 `board_analysis.py` 分别查看快照和榜单。质量命令读取本地数据并更新 `reports/` 中的 JSON 与 Markdown 报告。默认模式遇到 ERROR 返回非零退出码，严格模式也将 WARNING 视为失败。`viz.py` 生成 `report.html` 和 `data/charts/` 下的 PNG。质量报告和可视化产物都留在本地。

MySQL 同步为可选操作。`python sync.py --dry-run` 预览本地 SQLite 中的快照范围，`python sync.py` 按本地配置向 MySQL 写入。`python check.py` 是完整环境自检，会尝试检查配置的 MySQL 服务，离线验证请使用 unittest。

## 数据模型

- `movies_snapshot` 以 `(movie_id, snapshot_date)` 唯一标识影片快照。`movies_latest` 读取最新快照日。累计与首周票房以人民币元保存，`want_count` 为想看计数，`score_count` 为评分计数。
- `movies_board` 以 `(movie_id, board_type)` 标识榜单记录。`board_rank` 是源榜名次，`board_metric` 与 `board_metric_value` 表示原指标及其值。日票房榜、北美周榜、评分和想看分别按各自单位解释。
- 批次、候选和发布记录由对应模块显式初始化。影片或榜单快照是观察样本。日趋势需要足够且可比的连续快照，市场份额还需要同范围的市场分母。

## 目录结构

```text
.
├── run.py / spider.py / board.py       采集入口与来源解析
├── config.py / storage.py / sync.py   本地配置、存储与可选同步
├── analysis.py / board_analysis.py    快照与榜单分析
├── viz.py / check.py                  HTML 及图表、环境自检
├── batch.py / staging.py / publisher.py
├── quality/                           质量规则与命令行入口
├── tests/                             离线自动化测试
├── docs/                              技术文档和 Dashboard 设计
├── .env.example
└── requirements.txt
```

## 设计文档

- 工程设计参见[数据质量规则](docs/data_quality_rules.md)、[暂存与质量门禁](docs/staging_and_quality_gate.md)和[事务发布](docs/transactional_publishing.md)。
- Dashboard 规划参见[产品需求](docs/dashboard_prd_public.md)、[指标字典](docs/dashboard_metrics_public.md)、[信息架构](docs/dashboard_information_architecture_public.md)和[架构图](docs/dashboard_architecture.md)。
- [公开数据审计](docs/dashboard_data_audit_public.md)说明检查方法、数据模型和分析边界。[设计验收](docs/dashboard_6_1_acceptance_public.md)和[开发计划](docs/dashboard_implementation_plan_public.md)记录阶段状态。仓库总体后续方向见[路线图](ROADMAP.md)。
