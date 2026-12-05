# ortho_layer_breaker 契约与架构规范

## 1. 模块依赖拓扑（严格有向无环图）

```text
layer_config_registry (M1) ◄────── ortho_hash_bucketer (M2) ──► audience_targeting (M3)
         ▲                                    │
         │                                    ▼
circuit_rollback_switch (M6) ──────► exp_verdict_ledger (M7)
         │
         ▼
srm_chisq_monitor (M5) ────────────► exposure_window_join (M4)

ortho_hash_bucketer (M2) ──────────► exclusive_ticket (M8)
layer_config_registry (M1) ────────► exclusive_ticket (M8)
```

- 所有业务模块物理独立于 `src/ortho_layer_breaker/<module>/`，跨模块调用仅通过 `contracts.py` 与 `service.py` 公开门面，不穿透兄弟模块私有算法文件。
- 持久化状态统一落盘于 SQLite WAL 模式（`PRAGMA journal_mode=WAL`），支持并发读与串行写事务（`BEGIN IMMEDIATE`）。

## 2. 核心数据契约

### 2.1 `LayerConfigVersion`（M1）

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `layer_id` | `str` | 正交实验层唯一标识（如 `recall_layer`） |
| `layer_salt` | `str` | 实验层独立哈希盐值，确保跨层正交 |
| `version` | `int` | 严格递增版本号（受乐观锁 `expected_version` 保护） |
| `effective_from` / `effective_to` | `int` | 半开生效时间窗 `[effective_from, effective_to)` |
| `fallback_arm_id` | `str` | 熔断回切目标对照组标识 |
| `arms` | `tuple[BucketArmSpec, ...]` | 实验组列表（含 `log_weight`、`target_ratio`、`params`） |
| `config_hash` | `str` | 规范化配置 SHA-256 摘要，变更即触发分桶缓存失效 |
| `circuit_tripped` | `bool` | 是否已处于 SRM 熔断回切状态 |

### 2.1.1 `ExclusiveDecisionTicket`（M8）

同一 `request_id` 只产出一份决策单（`request_id` 唯一约束），含 `ticket_version`、`ticket_state`（`FINALIZED` / `BACKFILLED`）、`assignments`（逐层逐臂）、`withdrawn_excluded`、`identity_digest` 与 `ticket_digest`。每个 `TicketArmDecision` 记录 `status`（`ACTIVE` / `REPLACED` / `SUPPRESSED` / `WITHDRAWN_EXCLUDED`）、`decision_source`（`BUCKET_ASSIGNED` / `EXISTING_EXPOSURE_PRESERVED` / `COMPATIBLE_REPLACEMENT` / `COVERAGE_ARBITRATION` / `WITHDRAWN_TOMBSTONE`）、`coverage_value` 与 `original_arm_id`。

冲突裁定优先级：撤回墓碑 > 已有曝光保留 > 未曝光同层兼容臂改投（`stick_to_existing_exposure` 为真时永不改写已有曝光）> 高覆盖保留 / 低覆盖抑制。`ExclusivityRule.max_coexisting` 约束同一规则内可共存实验上限。相同 `request_id` 的稳定身份重试直接复用原决策单（版本与组合不变），身份不一致重试抛出 `REPLAY_IDENTITY_CONFLICT`。

### 2.2 `MultiLayerDecision`（M2）

每次在线流量请求返回跨正交层的完整 `MultiLayerDecision`，逐层记录 `config_version`、`config_hash`、`assigned_arm`、`bucket_slot`、`eligible`、`circuit_state`、`reason_code` 与 `cache_hit`，并按需批量持久化至 `routing_verdicts` 表。

### 2.3 `JoinOutcome`（M4）与 `SrmEvaluationReport`（M5）

- `ExposureWindowJoinService.join_events` 按最后触达因果规则匹配 `[expose_ts, expose_ts + attr_window_sec)` 内的点击/转化事件，同时统计 4 类拒绝原因：`rejected_future_cutoff_exposures`、`rejected_future_cutoff_events`、`rejected_pre_exposure_leakage`、`rejected_boundary_expired`。
- `SrmChisqMonitorService.evaluate_layer` 输出 `status`（`HEALTHY` / `SRM_DETECTED` / `CRITICAL_ZERO_EXPOSURE` / `UNEXPECTED_ARM_LEAK` / `INSUFFICIENT_SAMPLE` / `ZERO_TRAFFIC` / `EMPTY_CONFIG`）、`chi2_stat`、`p_value`、`zero_exposure_arms` 及逐组偏差明细。

### 2.4 `CircuitTripOutcome`（M6）与 `LedgerSnapshot`（M7）

- 当 SRM 异常达到熔断阈值时，`CircuitRollbackSwitchService` 依次执行：
  1. 调用 `LayerConfigRegistryService.apply_circuit_fallback` 原子生成 `circuit_tripped=True` 的新版本与新 `config_hash`；
  2. 更新 `circuit_states` 表状态为 `TRIPPED_FALLBACK` 并写入冷却截止时间戳 `cooldown_until`；
  3. 调用 `ExpVerdictLedgerService.record_circuit_transition` 追加哈希链记录（`prev_digest -> entry_digest`）。
- 后续流量经过 `OrthoHashBucketerService` 时，检测到 `config_hash` 变化即刻清空旧缓存并回切至 `fallback_arm_id`，同时把 `circuit_state="TRIPPED_FALLBACK"` 写入分流决策账本。

## 3. HTTP API 路由契约

| 方法 | 路径 | 职责 | 状态码 |
| --- | --- | --- | --- |
| `GET` | `/healthz` | 检查服务、SQLite WAL 状态与审计链完整性 | `200` |
| `GET` | `/routes` | 返回接口目录清单 | `200` |
| `POST` | `/api/layers/publish` | 发布新实验层配置（校验版本锁、时间窗重叠与定向纯净度） | `201` / `400` / `409` |
| `POST` | `/api/route` | 执行多正交层分流并写入分流决策账本 | `200` / `400` |
| `POST` | `/api/exclusive/route` | 为请求组装唯一互斥实验决策单（幂等重试复用原版本与组合） | `200` / `400` / `409` |
| `POST` | `/api/exclusive/backfill` | 为无决策单的请求补算墓碑安全决策单（不覆盖既有单） | `200` / `400` / `409` |
| `POST` | `/api/exclusive/late-records` | 将晚到层记录与撤回墓碑比对，撤回实验不得进入决策单 | `200` / `400` / `404` |
| `POST` | `/api/exclusive/withdraw` | 永久撤回某层/臂实验并写入墓碑 | `201` / `400` |
| `GET` | `/api/exclusive/ticket` | 查询决策单、晚到记录筛查结果与撤回墓碑清单 | `200` / `400` / `404` |
| `POST` | `/api/srm/evaluate` | 执行 SRM 卡方检验（支持直接计数或原始曝光点击关联）并可选自动熔断 | `200` / `400` / `404` |
| `GET` | `/api/verdicts` | 查询分流决策单、熔断切换审计链及各层健康汇总 | `200` |

## 4. SQLite WAL 表结构

- `layer_versions`：版本化实验层配置与回切来源指针（`UNIQUE(layer_id, version)`）。
- `circuit_states`：各实验层熔断状态机持久化表（`CLOSED` / `TRIPPED_FALLBACK` / `HALF_OPEN_PROBE`）。
- `routing_verdicts`：幂等追加的在线分流决策单表（`UNIQUE(decision_id)`）。
- `circuit_audit_log`：带 SHA-256 前驱摘要的防篡改熔断/恢复审计日志表。
- `exclusive_decision_tickets`：互斥实验决策单表（`UNIQUE(request_id)`，`ticket_digest` 防篡改）。
- `experiment_withdrawals`：实验撤回墓碑表（`UNIQUE(layer_id, arm_id)`，撤回后不可复活）。
- `exclusive_late_records`：晚到层记录筛查审计表（逐条记录 accepted/rejected 与原因）。
