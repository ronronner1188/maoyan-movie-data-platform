# 暂存、来源完整性与质量门禁

本模块通过调用方传入的 SQLite 连接运行。先显式调用 initialize_staging_schema(conn)，再使用现有批次 API 创建和开启采集批次。阶段 5.3 的初始化和测试仅用于临时数据库。暂存和门禁入口均不读写正式快照或榜单表。

## 暂存记录

collection_staged_records 通过 batch_id 关联 collection_batches。唯一键为 (batch_id, record_kind, source_key, record_key)。record_kind 支持 snapshot 和 board。record_key 为业务键的规范 JSON 数组，分别使用 [movie_id, snapshot_date] 和 [movie_id, board_type]。item_key 是与批次任务对照的键，默认等于 record_key，也可使用清单中的外部任务 ID。对应任务的 item_kind 须与 record_kind 一致。分页任务等辅助类型的状态仍纳入必需来源检查。

stage_record() 保存原候选、证据和规范 JSON 的 SHA-256。相同内容及证据重放会沿用原主键和时间。修改暂存内容会清除旧验收。同源同业务记录如果被归到不同任务，写入报错。跨来源出现同一业务键由门禁识别为重复。只有 COLLECTING 可写。暂存初始化、候选写入与验收结果失效均遵循批次事务边界。

## 来源清单

source_manifest 使用 version 1。required 默认为 true。清单可在创建时提供，也可在发现来源范围后通过 batch.record_source_manifest() 更新。

~~~json
{
  "version": 1,
  "sources": [
    {"source_key": "hot", "required": true, "expected_item_keys": ["film-1", "film-2"]},
    {"source_key": "classic100", "required": true, "expected_count": 100},
    {
      "source_key": "optional_source",
      "required": false,
      "completion_evidence": {
        "kind": "pagination_end",
        "source_ref": "fixture:source/last-page",
        "terminal_marker": "has_more=false",
        "item_keys": ["card-1"]
      }
    }
  ]
}
~~~

来源可以提供预期数量、预期任务键，或带来源引用和完整键清单的结束证据。结束证据接受 pagination_end、source_end、source_manifest。前两类还需非空 terminal_marker。键必须非空且唯一，多个范围声明须一致。批次层的 expected_count 只核对必需来源合计。单独的 completed 布尔值不足以证明完整性。显式零条仍需执行来源任务或有可核对的空清单结束证据。

- COMPLETE 要求范围已知、必需任务成功、任务与候选一一对应。
- INCOMPLETE 记录缺少来源、缺失或多出任务、计数差异、失败和未完成任务等。
- UNVERIFIABLE 表示缺少足以确定范围的来源证据。必需来源处于该状态时阻断门禁。

可选来源单独列出。默认允许终态失败的可选来源留作告警，且其计数不并入必需来源分母。所有来源的 PENDING 或 RUNNING 任务须先处理。可选来源若提交候选，其数据结构和任务关联仍须通过检查。eligible_sources 只列通过门禁的批次里完整的来源。

## 候选质量和状态

校验复用 quality/checks.py 的必填、电影 ID、唯一性、数值和日期规则。候选还须符合 JSON 类型、业务键、快照日期、成功任务关联和内容哈希。榜单排名使用正整数字符串，指标类型与分数、人数、人民币万元、万美元各自口径保留。榜单通过 evidence.card 提交完整的原始规范化卡片。门禁对比键、排名、指标和观察日期，并限制卡片与候选之间的变更只发生在 5.2 的详情白名单中。同一电影在不同榜单为两条独立记录。

evaluate_batch_gate() 统一在一个 SQLite 事务中检查、进入 VALIDATING，并保存 PASSED 或 REJECTED、带时区的检查时间、失败规则和原因、来源结果及整体候选哈希。来源覆盖不合格、数据 ERROR、异常日期或首周票房超累计均阻断。可选详情缺失或零评分等诊断性 WARNING 保留在报告中。strict=True 时所有 WARNING 和可选来源告警均阻断。初始化暂存表后，调用通用批次接口直接改成 PASSED 会被拒绝。

## 断点恢复

使用原有 batch.resume_batch() 恢复 FAILED 批次。重新选择工作时，get_resumable_items() 只返回 PENDING 和 FAILED。以往已成功的任务与候选保持原值。异常中断时正在运行的任务转为可重试，恢复事件保留原状态、尝试次数和错误。重新尝试使用 record_item_attempt()。成功后调用 record_candidate_success()，在同一事务保存任务结果及暂存行。若从旧的分步写入恢复，可用已成功任务留存的 payload 和证据补齐暂存，无需重新请求。恢复和候选变动都会使旧哈希及验收失效，必须重新运行来源和质量门禁。REJECTED 和 PUBLISHED 为终态。

来源引用、分页结束语义和原始卡片由后续采集适配器提供。离线门禁检查提供材料的结构、范围与一致性，实际来源协议的确认由采集侧负责。本阶段保存并冻结验收结果，正式发布及发布前复核留在后续阶段。
