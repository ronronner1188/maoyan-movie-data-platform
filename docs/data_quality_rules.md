# 数据质量规则

本工具读取当前项目的 SQLite、latest.csv 和 latest.json。SQLite 使用 URI mode=ro 和 query_only=ON，同一次数据库检查在一个读事务内完成。质量模块只依赖 Python 标准库。

## 判断依据

- 热映快照的粒度为影片与快照日，榜单的粒度为影片与榜单。跨榜上榜是独立记录。
- 必填快照字段为 movie_id、snapshot_date、title。必填榜单字段为 movie_id、board_type、title、board_rank、board_metric、board_metric_value、fetch_date。
- ERROR 影响脚本验收。WARNING 记录需复核的覆盖或口径问题，只有严格模式将其升级为验收失败。INFO 表示规则通过、统计信息或因先决条件缺失而跳过。规则数按本次输出的规则实例统计，分表、分字段的检查各是一项。单个问题的 occurrences 是命中记录、字段、重复键组或分组的数量，具体单位见检查描述。
- 报告中的热映电影数量使用最新视图中 category 为 hot 的有效 movie_id 去重计数。榜单的电影数量对有效 movie_id 全局去重。质量规则随当前数据变化计算。

## 数据库、标识与完整性

| 规则 ID | 字段或对象 | 判断与等级 | 处理建议 |
|---|---|---|---|
| db.file、db.read_only、db.integrity、db.read_failure | maoyan.db、query_only、integrity_check | 文件缺失、只读模式确认失败、完整性结果非 ok 或 SQLite 读取中断为 ERROR | 核对路径、访问权限或有效备份 |
| db.object、db.columns | movies_snapshot、movies_board、movies_latest | 校验数据库对象类型、合同字段及 INTEGER、REAL、TEXT 声明，缺列或类型不一致为 ERROR | 核对 SQLite 迁移与字段契约 |
| db.primary_key、db.unique_index | id、两套业务键 | 主键须为单列 id，业务键须有全量唯一索引和 NOT NULL；异常为 ERROR | 先核对受影响记录，再恢复约束 |
| db.latest_view | snapshot_date 与全部快照列 | 最新视图应逐行等于最新合法日期的所有快照记录，包含重复行计数；差异为 ERROR | 检查日期及视图定义 |
| data.required、data.movie_id | 必填字段、movie_id | NULL、空串、纯空白必填项为 ERROR，非空电影 ID 须为正整数 | 回查源记录或导入映射 |
| data.business_key | (movie_id, snapshot_date)、(movie_id, board_type) | 业务键重复为 ERROR；报告同时提供重复组数、组内记录数和超额行数 | 排查导入及分区键 |
| data.field_profile | 两表的关键字段及榜单详情字段 | INFO。分别报告 SQL NULL、空字符串、纯空白、数值零、必填缺失的次数 | 按字段语义处理占位及缺失 |

## 指标、日期与榜单

| 规则 ID | 字段或对象 | 判断与等级 | 处理建议 |
|---|---|---|---|
| data.numeric_range | 快照 score、score_count、box_office、box_first_week、want_count、duration；榜单 score、board_metric_value | 非空值须为有限、非负数。评分为 0 至 10，计数和片长为整数。越界或类型无效为 ERROR | 核对解析、单位和源字段 |
| snapshot.metric_missing | 评分、评分数、两种票房、想看人数、片长 | SQL NULL 或空白为 WARNING，数值零单独检查 | 标记有效分母并回查原始详情 |
| snapshot.zero_needs_review | score、duration | 数值零为 WARNING | 核对零值与未评分、片长未采集的口径 |
| snapshot.first_week_above_total | box_first_week、box_office | 两值可比较且首周大于累计时为 WARNING | 核对票房单位、来源和时间 |
| data.date_format | snapshot_date、release_date、fetch_date | 非空值必须是符合 YYYY-MM-DD 的合法日期，失败为 ERROR。采集日缺失由必填规则处理 | 校验日期格式和实际日历 |
| data.release_date_missing | release_date | 上映日缺失为 WARNING | 补齐后再进入上映时长指标 |
| data.date_plausibility | 快照日、抓取日、上映日、category | 采集日超过检查日，或热映上映日晚于该行快照日，为 WARNING。待上映电影和榜单允许未来上映 | 核对时区、榜单用途与热映分类 |
| board.coverage | board_type、movie_id、score、详情及指标字段 | INFO。按榜统计记录数、去重电影数、正评分数、重复键组、详情及指标完整率。指标完整率的分子为指标名非空且指标值有限非负的行，分母为榜单行数 | 复核各榜指标名称和单位 |
| board.optional_details | score、release_date、film_type、country、duration、box_office、box_first_week、director、star | 以榜单行数乘 9 为详情完整率分母。正且不超 10 的评分、正片长、合法日期、非空文本和非负票房为有效单元格。部分详情缺失发出汇总 WARNING | 保留卡片信息，按使用场景选择补录字段 |

榜单指标单位沿用现有采集模型。score 为分，want 为人，box_daily 为人民币万元，box_weekly 为万美元。报告按榜单及指标类型展示单位和记录数；遇到其他指标名称，单位为待确认。榜单详情票房可为 NULL；榜单卡片票房或想看指标以 board_metric_value 为准。

## 导出一致性

| 规则 ID | 对象 | 判断与等级 | 处理建议 |
|---|---|---|---|
| export.file、export.parse、export.fields | latest.csv、latest.json | 缺文件、解码或解析失败、列不符或行结构异常为 ERROR。字段名顺序可变化，字段集合以现有 17 列合同为准 | 核对导出编码、列和行宽 |
| export.row_counts | 两个导出及最新视图 | 比较可读来源的实际记录数，差异为 ERROR | 用同一快照批次生成两份导出 |
| export.movie_id、export.values | movie_id 与 17 个导出字段 | 无效或重复 ID、缺行、多行和逐字段差异为 ERROR，报告包含电影 ID、字段和差异类型。数值字段以 Decimal 规范化，整数列要求整数语义 | 核对导出批次、字段类型与 NULL 的表达方式 |

CSV 保留空字符串作为文本。对 release_date、box_office、box_first_week、yesterday_rank，SQLite 值为 NULL 而 CSV 同列为空单元格时认可这种导出表示。JSON 的 NULL、空字符串和零始终是不同的值。检查只使用数据库最新视图和对应导出，对已有 HTML 的批次归属及采集批次覆盖率留待后续验证。
