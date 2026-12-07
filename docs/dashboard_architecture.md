# Dashboard 产品架构与数据流

本文件描述产品结构和待实现的读取边界。字段核查方法与数据缺口见[公开数据审计](dashboard_data_audit_public.md)。5.x 工程能力见[质量规则](data_quality_rules.md)、[暂存与门禁](staging_and_quality_gate.md)和[发布设计](transactional_publishing.md)。

## 1 · 产品功能结构图

```mermaid
flowchart TD
    U["用户 · 市场分析、行业研究、业务"] --> D["Maoyan Movie Data Platform"]
    D --> O["P0 数据总览 · 范围、版本、样本 KPI"]
    D --> M["P0 电影分析 · 片单、筛选、排序"]
    D --> B["P0 票房分析 · 累计排行和单榜原指标"]
    D --> Q["P0 数据质量中心 · 字段画像与报告"]
    D --> E["批次管理中心 · P0 接入提示，P1 查询"]
    M -.-> MD["P1 电影详情与图表联动"]
    Q -.-> QD["P1 规则与异常行定位"]
    E -.-> ED["P1 批次、任务、发布与版本"]
```

## 2 · 数据处理架构图

实线分别表示现有流程或已实现模块内部路径。虚线标出编排接入和 Dashboard 读取设计。

```mermaid
flowchart LR
    SRC["猫眼来源"] --> C["spider.py / board.py · 采集与卡片保留"]
    C --> LEG["现有 run.py / storage.py · 旧存储路径"]
    LEG --> LDB["SQLite 历史样本 · 用户本地准备"]
    LDB --> QA["quality/checks.py · 只读画像与对账"]
    QA --> QR["现有历史质量报告"]
    C -. "后续采集编排接入" .-> BA["batch.py · 批次与任务"]
    BA --> ST["staging.py · 暂存和来源完整性"]
    ST --> G["复用质量规则 · 门禁 PASSED 或 REJECTED"]
    G --> P["publisher.py · 二次验收及 SQLite 事务发布"]
    P --> DB["正式分区及发布记录 · 同一提交"]
    DB --> X["版本化 CSV、JSON、manifest 与 current.json"]
    DB -. "待实现只读读取" .-> R["Dashboard 版本读取与验证"]
    X -.-> R
    QR -.-> R
    LDB -. "显式历史样本" .-> R
```

`run.py` 的现有直接写入和采集后的质量对账，不等于批次式安全发布已接入采集入口。批次、暂存和发布代码及测试已经存在；正式批次运营数据尚未接入。现有 MySQL 使用为历史路径，本 Dashboard 的供数契约指向 SQLite。见 [run.py](../run.py)、[publisher.py](../publisher.py)、[数据与代码审计](dashboard_data_audit_public.md)。

## 3 · 页面导航结构图

```mermaid
flowchart TD
    S["侧边栏 · 来源模式、导航、当前域版本"] --> O["Overview"]
    S --> M["Movie Analytics"]
    S --> B["Box Office"]
    S --> Q["Data Quality"]
    S --> E["Batch Management"]
    O -. "P1 带版本查看片单" .-> M
    O -. "查看数据质量" .-> Q
    M -. "P1 选择影片查看累计表现" .-> B
    E -. "P1 选择可核验版本" .-> O
    Q -. "P1 已关联的批次" .-> E
```

电影分析与票房分析可以传版本和明确的筛选键。质量页与批次页使用自己的筛选上下文。跨域浏览只携带适用的版本标识。

## 4 · Dashboard 读取与数据流转图

```mermaid
flowchart TD
    A["用户刷新或切换版本"] --> B["打开 SQLite mode=ro · 校验 query_only"]
    B --> C{"读取模式"}
    C -- "默认正式发布" --> D["按任务类型、范围、状态查 COMPLETE 发布"]
    D --> E["核验批次关联、冻结结果、manifest 及文件哈希"]
    E -- "通过" --> F["固定版本 · SQLite 冻结结果作为读数输入"]
    E -- "失败" --> X["版本异常或未接入 · 保留已验证状态"]
    C -- "显式历史样本" --> G["同一读事务查询指定快照日和独立榜单观察"]
    F --> H["按域规范化与聚合 · Pandas 规划"]
    G --> H
    H --> I["按页面呈现 · Streamlit / Plotly 规划"]
    B --> J["读取字段画像或历史质量报告"]
    J --> K["展示版本关联、检查阶段和时间"]
```

## 读取契约

- 使用新建的只读仓储接口，禁止导入含目录创建、写库或迁移副作用的调用路径。以 SQLite URI `mode=ro` 打开并确认 `query_only = ON`。将一个刷新周期的读取结果固定到明确版本或同一 SQLite 读事务。对活动库避免使用会跳过 WAL 更新的 immutable 模式。
- 正式模式同时核对 `collection_batches.batch_status='PUBLISHED'` 与 `publication_records.publication_status='COMPLETE'`。以 `target_scope`、`task_type`、`commit_order` 确定候选版本。快照按所选业务日取最新符合条件的版本，榜单只读取某个明确版本覆盖的榜单。若该域无完整发布，显示未接入或待导出。
- 验证发布行的冻结结果哈希、版本目录 `manifest.json` 的哈希和标识，以及 manifest 声明的 CSV、JSON 哈希。校验对象及记录数与冻结内容一致。路径限制在受控根目录。全局 `current.json` 可展示最后成功导出的版本，其任务类型可能与所选页不同。
- 业务版本标识优先使用 publication_id、batch_id、commit_order、target_scope；历史样本展示读取时间和来源标识，数据文件如可稳定快照化可记录 SHA-256。质量检查不能靠同日或相同行数自动绑定到版本。已绑定的候选门禁仍标明候选阶段。
- 旧 CSV 和 JSON 只作对账或辅助证据。Dashboard 不刷新兼容文件。正式发布、采集、迁移及导出恢复都由独立写入端负责。
