# Dashboard 指标字典（公开版）

每行给出指标编码、业务意思、公式、统计粒度与范围、来源字段、更新时机、单位、可计算状态和限制。字段核查方法见[公开数据审计](dashboard_data_audit_public.md)。公式和门槛为设计口径，运行结果应按所选数据版本复算。

## 计算契约

- **直接**表示当前字段足以查询。**需加工**表示需要规范化、去重、派生、版本匹配或明确的规则。**暂缺**表示当前本地证据或分母不足。代码中存在模块只证明设计和实现存在，运营指标还要有真实记录。
- 快照数据指选定的正式快照版本及业务日。正式模式读取 SQLite 内经验证的 publication_records.export_payload，版本范围来自 target_scope。历史样本模式才读取 movies_snapshot 指定日，默认最新日对应 movies_latest。快照数据 的快照电影主键是 (movie_id, snapshot_date)。总览默认 category=hot，标注“样本热映”。
- 榜单数据指选定的榜单版本。历史样本模式才读取 movies_board。每条数据以 (movie_id, board_type) 识别，fetch_date 是观察日，无法作为完整榜单历史。榜单的汇总口径须注明采用记录行还是 distinct movie_id。
- 质量报告指历史质量报告或候选门禁结果。两者与正式记录的检查结果分别标识。当前字段画像指已绑定版本的即时只读字段画像。工程台账指批次、任务和发布记录。实例不存在时使用未接入状态，仅在可读表确已无匹配记录后展示合法计数 0。
- 更新“刷新”指用户成功只读重载或切换有效版本与适用筛选；“验收”指已有检查输出更新或绑定版本变化；“发布记录”指只读刷新后由已存在的实际记录重新计算。采集频率不由 Dashboard 承诺。
- SQL 聚合保留 NULL 与有效 0 的差别。百分比分母为 0 显示“无可计算样本”。缺失值分开统计 NULL、空串、纯空白和零。有效评分按 0 < score ≤ 10；score_count > 0 不能替代该规则。文本空白判断使用去首尾空白后的值。
- 金额计算保留原单位，显示层转换且注明单位。排行榜保留稳定的并列次序，同金额优先 movie_id，榜单排名取正整数文本解析结果。累计票房不跨日期求和。
- 同片跨榜只在单一榜单版本里去重。选定快照与榜单结合时，先按电影和当前榜单切片去重，再做影片级过滤或明细展开。汇总金额前始终回到一部影片一行的快照粒度。

## A · 数据概览

| 编码与名称 | 业务定义及公式 | 统计口径 | 来源与字段 | 更新 · 单位 | 状态与限制 |
|---|---|---|---|---|---|
| OV_FILMS 快照样本影片数 | 选定热映快照中 COUNT DISTINCT(movie_id) | 快照数据 单日，正整数 ID，category=hot | 快照数据.movie_id, category, snapshot_date | 刷新 · 部 | 直接 · 只覆盖所选采样范围 |
| OV_VALID 有效电影记录数 | 有合法日期、正整数 ID 和非空白片名的 COUNT DISTINCT(movie_id) | 快照数据 一部影片一行，现有重复异常由质量标识 | 快照数据.movie_id, title, snapshot_date | 刷新 · 部 | 需加工 · 衡量关键字段可用性 |
| OV_SNAPSHOT_DAY 最新样本快照日 | MAX(snapshot_date) | 当前所选来源或正式版本可见的合法快照日期 | 快照数据.snapshot_date | 刷新 · 日期 | 直接 · 选了旧版本时另标“当前所选日期” |
| OV_BOARD_ROWS 榜单记录数 | COUNT(*) | 榜单数据 选中榜单的影片与榜单行 | 榜单数据.movie_id, board_type | 刷新 · 条 | 直接 · 记录总数包含同一影片在不同榜单的记录 |
| OV_BOARD_FILMS 榜单去重影片数 | COUNT DISTINCT(movie_id) | 榜单数据 选中榜单并集，按正整数 ID | 榜单数据.movie_id, board_type | 刷新 · 部 | 直接 · 对选中榜单范围内的影片去重 |
| OV_BOARD_TYPES 榜单类型数 | COUNT DISTINCT(board_type) | 榜单数据 有记录且类型非空的榜单 | 榜单数据.board_type | 刷新 · 类 | 直接 · 按有有效记录的榜单类型去重 |
| OV_CROSS_BOARD 跨榜影片数 | 按 movie_id 分组，COUNT DISTINCT(board_type)>1 的影片数 | 榜单数据 所选榜单范围，跨榜均保留 | 榜单数据.movie_id, board_type | 刷新 · 部 | 直接 · 缩小榜单范围时重算 |
| OV_OBSERVED_AT 数据观察时间 | 快照显示 MAX(crawl_time) 与 snapshot_date，榜单显示 MAX(fetch_date) | 快照数据 或 榜单数据 分开，仅对合法时间值比较 | 快照数据.crawl_time, snapshot_date；榜单数据.fetch_date | 刷新 · 时间或日期 | 直接 · 榜单观察日只有日精度。冻结版本缺 crawl_time 时显示“采集时刻未知”。发布时间另见 ENG_PUBLISHED_AT |

## B · 电影分析

| 编码与名称 | 业务定义及公式 | 统计口径 | 来源与字段 | 更新 · 单位 | 状态与限制 |
|---|---|---|---|---|---|
| MV_GENRE_FILMS 各类型影片数 | 拆分原标签、去空白并去重，按类型 COUNT DISTINCT(movie_id) | 快照数据，拆分逗号、中文逗号、顿号或分号，同片同标签只算一次 | 快照数据.film_type, movie_id | 刷新 · 部 | 需加工 · 同片可属多个类型，详情未覆盖时标注 |
| MV_GENRE_COVER 类型覆盖率 | 有至少一个非空标签的影片数 ÷ 观察影片数 | 快照数据 按 movie_id 去重 | 快照数据.film_type, movie_id | 刷新 · % | 需加工 · 榜单样本单独标注详情覆盖 |
| MV_SCORE_BINS 评分分布 | 将正评分放入 (0,6)、[6,7)、[7,8)、[8,9)、[9,10]，各段计数 | 快照数据 每片一分，缺失或零评分单列标签 | 快照数据.movie_id, score | 刷新 · 部 | 需加工 · 榜单模式指定单榜或明确按榜单记录统计 |
| MV_SCORE_MEAN 平均有效评分 | AVG(score) 且 0 < score ≤ 10 | 快照数据 单日及同一筛选，显示有效 n | 快照数据.score, movie_id | 刷新 · 分 | 直接 · 保留未评分状态并显示有效样本数 |
| MV_SCORE_COVER 评分有效率 | 正常有效评分样本数 ÷ 所选样本数 | 快照数据 按影片去重，榜单数据 按榜单记录单列，跨榜有效或唯一影片另算 | 快照数据 或 榜单数据.score, movie_id；榜单数据.board_type | 刷新 · % | 直接 · 评分计数大于零的零分记录单独标识 |
| MV_RELEASE_YEAR 上映年份分布 | 将合法 ISO 上映日期提取年份并分组计数 | 快照数据 按去重影片计，榜单数据 单榜可计影片，多榜聚合默认按榜单记录并标注 | 快照数据 或 榜单数据.release_date, movie_id；榜单数据.board_type | 刷新 · 部或条 | 需加工 · 日期缺失单列，合法的未来上映日可展示 |
| MV_INTEREST_SUM 想看计数总和 | SUM(want_count) 并同时提供字段覆盖数量 | 快照数据 单一快照，不对跨榜卡片的想看榜数值复用 | 快照数据.want_count, movie_id | 刷新 · 计数 | 直接 · 对影片计数相加，无法获取跨电影去重用户数 |

## C · 票房与榜单

| 编码与名称 | 业务定义及公式 | 统计口径 | 来源与字段 | 更新 · 单位 | 状态与限制 |
|---|---|---|---|---|---|
| BO_CUM_SUM 样本累计票房 | SUM(box_office)，排除 NULL 与无效金额 | 快照数据 单一快照日和筛选内影片 | 快照数据.movie_id, box_office, snapshot_date | 刷新 · 人民币元 | 直接 · 汇总样本各片截至观察时点的累计票房 |
| BO_CUM_TOP 累计票房排名 | 按 box_office DESC，movie_id ASC，取前 N | 快照数据 有效票房影片，每片一行，未指定 N 时 P0 显示前 10 | 快照数据.movie_id, title, box_office | 刷新 · 名次、人民币元 | 直接 · 对所选快照内的有效票房排序 |
| BO_CUM_MEAN 平均累计票房 | SUM(有效 box_office) ÷ COUNT(有效 box_office) | 快照数据 单日，含有意义的 0，忽略缺失 | 快照数据.box_office, movie_id | 刷新 · 人民币元/部 | 直接 · 同时报告有效样本数 |
| BO_CUM_COVER 累计票房覆盖率 | 有有限非负累计票房的影片数 ÷ 样本影片数 | 快照数据 单日按电影去重 | 快照数据.box_office, movie_id | 刷新 · % | 需加工 · 仅描述选定样本字段的覆盖率 |
| BO_CUM_BINS 累计票房区间分布 | 以 [0,1亿)、[1亿,5亿)、[5亿,10亿)、[10亿,+∞) 分桶，输出计数 | 快照数据 单一快照。缺失和异常单列 | 快照数据.box_office, movie_id | 刷新 · 部 | 需加工 · 取数可用。P1 分桶阈值为展示设计，区间以人民币元确定 |
| BO_FIRST_WEEK_RATIO 首周票房占比 | box_first_week / box_office，分母须大于零，首周金额须存在且合法 | 快照数据 逐片，展示有效 n，不平均为市场份额 | 快照数据.box_first_week, box_office, movie_id | 刷新 · % | 需加工 · 仅说明累计票房的首周集中度，缺失与无效值单列 |
| BO_SCORE_REL 评分与累计票房关系 | 对同片有效 score、box_office 配对，展示散点，可计算 Pearson；零方差时留空 | 快照数据 同一日期，仅有效配对；显示 n | 快照数据.movie_id,title,score,box_office | 刷新 · 元、分、无量纲 | 需加工 · P1 在 n<10 时隐藏系数。这是展示门槛，相关不能支持预测或因果 |
| BO_BOARD_VALUE 榜单原始名次与指标 | 展示 board_rank 及 board_metric_value，先按原名次再按 movie_id 排序 | 榜单数据 单榜及观察日；跨榜只允许同指标、币种、周期及可比范围的分面 | 榜单数据.board_type, board_rank, board_metric, board_metric_value, fetch_date, movie_id | 刷新 · 名次及对应单位 | 直接 · score 分，want 人，box_daily 人民币万元，box_weekly 万美元。名次保留榜单口径 |
| BO_CUM_DAILY_DELTA 连续日累计增量 | 同一影片相邻业务日的累计值差，按共同影片汇总，单独报告修订及缺口 | 快照数据 至少两个可比连续日期、同范围和有效共同样本 | 快照数据.movie_id,snapshot_date,box_office，另需范围证据 | 可比采集后 · 元 | 暂缺 · 单日数据不足以形成趋势。负差保留并作修订提示 |
| BO_FILM_DAILY 全样本单片单日票房 | 同范围内，使用独立的日票房事实或可靠同片日差 | 影片与日期 | 当前只有 榜单数据 日票房榜指标，快照数据 无单日票房列 | 专用事实接入后 · 元/日 | 暂缺 · 日票房榜可展示一个观察日的榜内样本，无法作为全片清单 |
| BO_MARKET_SHARE 全国市场份额 | 样本同口径票房 ÷ 同范围同日的市场总票房 | 市场范围一致 | 缺全国分母、范围及来源契约 | 接入外部权威口径后 · % | 暂缺 · 当前不能推出全国市场份额 |
| BO_DAILY_NORMALIZED 上映日均估算 | 累计票房 ÷ 截至所选快照日的有效上映天数 | 需决定首日是否计入、上映地区和重新上映口径 | 快照数据.box_office, release_date, snapshot_date | 口径确认后 · 元/天 | 需加工 · 日期和金额存在。P2 规划估算值，排除非法日期；现有脚本用运行日作分母，P0 不复用 |

## D · 数据质量

| 编码与名称 | 业务定义及公式 | 统计口径 | 来源与字段 | 更新 · 单位 | 状态与限制 |
|---|---|---|---|---|---|
| DQ_FIELD_PROFILE 字段缺失画像 | 各字段分别计 SQL NULL、空串、纯空白、数值零，按规则可同时计必填缺失 | 当前字段画像 当前选定版本或 质量报告 报告绑定的完整表，保留来源 | 快照数据、榜单数据 及 质量报告.results 中 data.field_profile | 刷新或验收 · 单元格数 | 需加工 · 各缺失类型和数值零分开统计 |
| DQ_REQUIRED_MISSING 必填字段缺失率 | 规则定义的缺失必填单元格 ÷（行数 × 必填字段数） | 每张源表分别算；NULL、空串与纯空白视为必填缺失 | 快照数据.movie_id,snapshot_date,title；榜单数据.movie_id,board_type,title,board_rank,board_metric,board_metric_value,fetch_date | 刷新或验收 · % | 需加工 · 分子单位为单元格 |
| DQ_DETAIL_COVER 榜单详情完整率 | 1 - 不可用详情单元格数 ÷ (榜单行数 × 9) | 按 榜单数据 内 board_type，评分、上映日、类型、地区、片长、累计/首周票房、导演、主演 | 榜单数据.score,release_date,film_type,country,duration,box_office,box_first_week,director,star；质量报告.board.coverage | 刷新或验收 · % | 需加工 · 复用 _detail_available，按榜单标示各字段适用性 |
| DQ_DUP_KEYS 重复业务键组数 | 按当前业务键分组，统计 COUNT(*)>1 的组数，附超额行 | 快照数据 为影片与快照日，榜单数据 为影片与榜单 | 快照数据 或 榜单数据.movie_id, snapshot_date/board_type；质量报告.data.business_key | 刷新或验收 · 组 | 直接 · 跨榜同片属于合法记录 |
| DQ_ANOMALY_ROWS 数据异常命中记录数 | 对数值或日期错误按源表业务键去重，另展示命中规则和字段 | 同一次检查、同一源表；不与规则数相加 | 质量报告.results 中 data.numeric_range、data.date_format 的 details，或 当前字段画像 复用相同规则 | 刷新或验收 · 条 | 需加工 · 与错误规则数不同。身份缺失的异常按行定位，无法定位时单列 |
| DQ_RULE_RATE 检查规则通过率 | passed_rules / (total_rules - skipped_rules)，显示分子、分母和 ERROR/WARNING/INFO | 仅一份质量报告或一个候选门禁版本 | 质量报告.summary 及 质量报告.results.status/severity | 验收 · % | 直接 · 未绑定数据版本时仅显示历史检查口径 |
| DQ_CHECKED_AT 质量检查时间 | 取 checked_at，并显示数据版本、阶段和快照日的关联状态 | 单份报告。历史落盘、暂存候选、正式读后检查分开 | 质量报告.checked_at, schema_version, database_path, metrics.snapshot_date；批次 quality_result.checked_at | 验收 · 带时区时间 | 直接 · 按报告版本展示，缺少绑定证据时标为未关联 |

## E · 数据工程

| 编码与名称 | 业务定义及公式 | 统计口径 | 所需字段与表 | 更新 · 单位 | 状态与限制 |
|---|---|---|---|---|---|
| ENG_BATCHES 批次数 | COUNT DISTINCT(batch_id) | 选择批次创建时间、task_type、状态 | collection_batches.batch_id,created_at,task_type,batch_status | 发布记录 · 批 | 暂缺 · 正式运营数据接入后按实际批次计算 |
| ENG_TASK_OK 成功任务数 | 对 item_status='SUCCEEDED' 的任务行计数 | 选定批次或明确创建时间范围内的唯一任务，统计当前终态 | collection_batch_items.batch_id,item_id,item_status | 发布记录 · 项 | 暂缺 · 与 attempts 分开 |
| ENG_TASK_FAIL 失败任务数 | 对 item_status='FAILED' 的任务行计数 | 同上，重试后当前状态与历史失败事件分别展示 | collection_batch_items.batch_id,item_id,item_status,attempts,last_error | 发布记录 · 项 | 暂缺 · 无完整逐次尝试事件表 |
| ENG_GATE_RATE 批次验收通过率 | 当前保留有效门禁结果中 PASSED ÷ (PASSED + REJECTED) | 每批当前有效验收一次，按 quality_result.checked_at 过滤 | collection_batches.batch_id,quality_result.status,quality_result.checked_at | 验收 · % | 暂缺 · 恢复后清除的旧结果不构成完整历史分母 |
| ENG_PUBLISH_OK 数据库已提交批次数 | COUNT DISTINCT(batch_id) 且 published_at 有值 | 选择发布时间区间与目标范围，包含导出待恢复 | publication_records.batch_id,published_at,target_scope,publication_status | 发布记录 · 批 | 暂缺 · 与文件完成次数区分 |
| ENG_PUBLISH_FAIL 当前发布失败记录数 | 对 publication_status='FAILED' 且 published_at 为空的发布记录计数 | 每批当前发布记录一次，按更新时间窗口；导出待恢复单列 | publication_records.batch_id,publication_status,published_at,updated_at,error_message | 发布记录 · 条 | 暂缺 · 记录当前状态，不是所有失败尝试次数 |
| ENG_EXPORT_OK 已完成导出版本数 | COUNT DISTINCT(batch_id) 且状态 COMPLETE 并校验清单与文件 | 按批次版本，使用导出时间与任务类型 | publication_records.batch_id,publication_status,export_path,manifest_hash,exported_at；manifest.json | 发布记录 · 个 | 暂缺 · 仅计算已核验的正式版本，旧 CSV/JSON 归档不计 |
| ENG_EXPORT_PENDING 导出待恢复批次数 | 发布时间有效且状态为 DB_COMMITTED 或 EXPORTING 的 COUNT DISTINCT(batch_id) | 每批当前发布记录一次 | publication_records.batch_id,publication_status,published_at,error_message | 发布记录 · 批 | 暂缺 · 显示时不等同于写库失败 |
| ENG_PUBLISHED_AT 数据库发布时间 | 所选已提交版本的 published_at | 单一 publication_id，结合导出完成信息显示 | publication_records.publication_id,published_at,commit_order；manifest.exported_at | 发布记录 · 带偏移时间 | 暂缺 · 本地历史样本显示采集时间，不用质量检查时间替代 |

当前没有核实的市场总体分母、票房预测标签、排片与地域分区。产品中的时间范围、排名、同比、环比和市场份额组件须按上述字段前提设计。关键依据见 [质量规则](data_quality_rules.md)、[发布事务](transactional_publishing.md)、[采集与字段说明](../README.md#数据模型)。
