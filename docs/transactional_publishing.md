# SQLite 事务发布与版本化导出

5.4 通过调用方传入的 SQLite connection 和显式导出目录运行。初始化、发布和恢复的验收均使用独立临时数据库与临时目录。模块导入无副作用。现有 README 和采集入口沿用原操作方式，本模块由后续编排显式调用。

## 发布记录与前置条件

initialize_publication_schema(conn) 显式初始化批次管理、暂存和 publication_records，保留现有业务表及 movies_latest 定义。publication_records 以 publication_id 为主键，以 batch_id 为唯一外键。还保存发布状态、预检与分区哈希、目标范围、提交顺序和时间、原导出根路径、版本路径、清单哈希、数据库读回的导出行及其哈希、详情冲突和错误。状态依次使用 PREPARING、DB_COMMITTED、EXPORTING、COMPLETE。写库失败为 FAILED，导出失败回到 DB_COMMITTED 并保留错误供恢复。

validate_before_publish(conn, batch_id) 返回 passed、errors、warnings、candidate_hash、input_hash、target_scope。它复跑 5.3 的来源完整性和候选质量评估，并比对之前的门禁收据。candidate_hash 绑定暂存记录原文及证据，input_hash 绑定任务、来源清单、快照日、预期数和目标范围。旧门禁结果缺少 input_hash 时，须在允许的状态流转内重跑验收。可选失败来源单列，来自未通过来源的候选不获得发布资格。未验收成功、必需来源未知、未完成任务、记录或哈希变化、来源或业务范围不匹配均阻断。

## 目标范围与字段

- 快照任务使用 task_type=snapshot ，target_scope 格式示例为 `{"snapshot_date":"YYYY-MM-DD"}`。只替换该日期，且日期必须与批次的 snapshot_date 一致。
- 榜单任务使用 task_type=board 和 target_scope={"board_types":["daily_box","want_all"]}。只替换列出的榜单，其他榜单保持原样。来源可指定 partition，将范围约束在指定日期或榜单内。
- 空分区默认拒绝。调用方必须启用 allow_empty=True，并且该分区有通过完整性检查的必需来源、空任务键清单和有效的结束证据。多分区时，空结果来源须显式绑定目标榜单。
- 榜单替换时，沿用 5.2 的详情字段名单。新卡片的空值优先用同榜已有有效详情补齐。存在唯一一致的跨榜静态详情时可补缺；记录冲突字段和各榜值。评分和评分数的回填只使用同榜已有值。新卡片的归属、名次、原始指标和观察日期不从旧卡片或其他榜单借用。

## 提交与幂等

先将 PREPARING 记录和授权范围的旧行指纹写入 SQLite。在后续写事务内重新验收，确认候选、输入和旧分区均未变化。显式列绑定和带占位符的分区条件控制删除及插入。提交前验证写回行、业务规则、最新视图及 SQLite 完整性检查。正式行替换、PUBLISHED、DB_COMMITTED 与冻结的导出行在同一事务提交。使用 BEGIN IMMEDIATE；已有调用方事务时使用 SAVEPOINT。调用方事务模式下先返回 EXPORT_PENDING，调用方提交后才允许恢复导出。

提交前失败回滚数据和状态，并尽可能记录错误。尚未提交的 FAILED 或中断的 PREPARING 可以用 retry_failed=True 明确重试，须匹配原导出目录、原候选证据及当前旧分区指纹。已提交批次不再次写正式表，只能补做导出。已完成批次的重复调用返回 ALREADY_COMPLETE。

## 文件版本与恢复

~~~text
<export_root>/
  batch_<batch_id>/
    latest.csv
    latest.json
    manifest.json
  current.json
~~~

CSV 和 JSON 使用正式表写回后、在同一 SQLite 事务内固定的行生成。即使随后同一范围被再次发布，也可以恢复旧批次的文件。每个版本含 batch_id、publication_id、snapshot_date、target_scope、exported_at、database_candidate_hash、csv_sha256、json_sha256、row_count、export_schema_version、commit_order 和 export_payload_sha256。数据库保存 manifest 的 SHA-256。快照导出保留原 17 字段格式，榜单导出使用榜单字段。

先在导出根目录下的临时目录写入并核验三份文件，再将完整目录安装为不可变版本。已有目录逐文件校验，差异时拒绝覆盖。current.json 指向同一发布库中已成功导出的最新提交顺序。临时文件与指针位于同一文件系统，指针用 os.replace 原子更新，旧批次补导出时不会让指针倒退。此组件不写旧的 data/latest.csv、data/latest.json 或 report.html。

| 故障 | 结果与恢复 |
|---|---|
| 数据库写入或提交失败 | 旧正式分区和旧导出保持，批次仍可按失败记录判断能否重试 |
| CSV 或 JSON 失败 | 正式库已提交，旧指针保持，恢复用冻结的数据库读回行重新生成 |
| 版本文件完整而指针未更新 | 核对版本和哈希，验证后补做指针 |
| 指针已更新而 COMPLETE 未提交 | 恢复时识别并核验已安装版本，补做状态 |

故障后通过 get_publication(conn, batch_id) 查询。已提交记录用 recover_publication(conn, batch_id, 原导出根目录) 补做，恢复只执行文件步骤。SQLite 和文件系统有各自的提交边界。根目录应由同一发布数据库独占管理；当前指针为所有发布类型共用，历史数据和榜单的展示分流由后续消费层负责。导出使用库内冻结副本，需在后续部署中制定留存策略。文件恢复覆盖已验证的进程中断场景。
