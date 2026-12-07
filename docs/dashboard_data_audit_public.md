# Dashboard 数据与代码审计（公开版）

本文保留结构审计方法、字段口径和代码能力边界。公开仓库不包含采集数据库、业务记录、导出和生成报告。读者可对自己准备的兼容数据运行下列检查。

## 只读核查方法

用 SQLite URI 的 `mode=ro` 打开数据库，并设置 `PRAGMA query_only=ON`。检查库结构、字段声明、索引和视图定义，分别统计总行数、业务键去重数和缺失类型。当数据文件已确认冻结且不存在活动旁文件时，可用 `immutable=1` 审阅该副本。

```sql
SELECT type, name, tbl_name
FROM sqlite_master
ORDER BY type, name;
PRAGMA table_info(movies_snapshot);
PRAGMA table_info(movies_board);
PRAGMA index_list(movies_snapshot);
PRAGMA index_list(movies_board);

SELECT snapshot_date, COUNT(*) AS rows, COUNT(DISTINCT movie_id) AS films
FROM movies_snapshot
GROUP BY snapshot_date;

SELECT board_type, board_metric, COUNT(*) AS rows, COUNT(DISTINCT movie_id) AS films
FROM movies_board
GROUP BY board_type, board_metric;

SELECT movie_id, COUNT(DISTINCT board_type) AS boards
FROM movies_board
GROUP BY movie_id
HAVING COUNT(DISTINCT board_type) > 1;
```

## 业务对象和字段

- `movies_snapshot` 按 `(movie_id, snapshot_date)` 标识快照。主要字段为影片 ID、标题、上映日期、类型、地区、时长、主创、源链接、评分、评分计数、累计票房、首周票房、想看计数、昨日名次、分类和采集时间。
- `movies_latest` 投影最大快照日期的记录，用于对账最新 CSV、JSON 和本地分析，统计时需保留快照日期。
- `movies_board` 按 `(movie_id, board_type)` 标识榜单记录，另有原始名次、指标类型、值和观察日。一个影片可有多条榜单记录。按影片连接到快照时，先固定榜单切片和去重方式，避免重复加总快照票房。
- `sqlite_sequence` 保存自增序列。业务计数从各业务表查询。

## 质量和分析限制

- 按[质量规则](data_quality_rules.md)检查对象、必填字段、日期、数值、业务键和导出对账。SQL NULL、空串、纯空白与业务零值单独解释。CSV 与 JSON 对账时先统一字段映射和类型，再按影片键比对。
- 累计票房和单榜原始指标分别解读。跨榜或跨日需要确认范围、粒度、币种和单位。全国市场份额需要独立的同口径分母，趋势需要可比的连续快照。
- 本地生成的质量报告有独立检查时间。把质量结论用于正式版本之前，应通过发布记录或同期校验建立明确关联。

## 代码与发布边界

[采集入口](../run.py)通过[存储模块](../storage.py)直接写入本地数据。[批次](../batch.py)、[暂存](../staging.py)与[事务发布](../publisher.py)模块可由调用方显式使用。正式批次运营数据尚未接入。Dashboard 读取设计应检查业务表、工程表和可核验的发布状态，并区分未接入、空结果和待恢复。参见[指标字典](dashboard_metrics_public.md)与[分析架构](dashboard_architecture.md)。
