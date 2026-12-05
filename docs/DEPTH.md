# ortho_layer_breaker 技术深度与模块登记表

- 项目名称：`ortho_layer_breaker`（搜推正交分层 A/B 实验哈希分桶、SRM 流量失配检测与自动熔断回切服务）
- 领域：AI/ML - 搜索与推荐
- 形态：CLI/API（Python 3.11 纯标准库后端）
- 持久化机制：SQLite WAL（`PRAGMA journal_mode=WAL`）+ 原子 JSON 清单导出

## 功能模块

| 编号 | 模块子包 | 核心职责 | 核心源码 | 专属测试 |
| --- | --- | --- | --- | --- |
| M1 | `layer_config_registry` | 正交实验层配置版本库、半开生效时间窗重叠拦截与乐观锁版本递增 | `src/ortho_layer_breaker/layer_config_registry/contracts.py`、`src/ortho_layer_breaker/layer_config_registry/version_schedule_guard.py`、`src/ortho_layer_breaker/layer_config_registry/service.py` | `tests/test_layer_config_registry.py` |
| M2 | `ortho_hash_bucketer` | 加盐 SHA-256 正交多层哈希分桶、log-sum-exp 权重分配与 `config_hash` 缓存失效 | `src/ortho_layer_breaker/ortho_hash_bucketer/contracts.py`、`src/ortho_layer_breaker/ortho_hash_bucketer/salted_hash_allocator.py`、`src/ortho_layer_breaker/ortho_hash_bucketer/service.py` | `tests/test_ortho_hash_bucketer.py` |
| M3 | `audience_targeting` | 分桶前受众定向谓词评估、语义版本比较、确定性 holdout 与后验字段拦截 | `src/ortho_layer_breaker/audience_targeting/contracts.py`、`src/ortho_layer_breaker/audience_targeting/predicate_evaluator.py`、`src/ortho_layer_breaker/audience_targeting/service.py` | `tests/test_audience_targeting.py` |
| M4 | `exposure_window_join` | 曝光到点击/转化的严格半开归因窗口关联、最后触达去重与未来事件阻断 | `src/ortho_layer_breaker/exposure_window_join/contracts.py`、`src/ortho_layer_breaker/exposure_window_join/window_attribution_joiner.py`、`src/ortho_layer_breaker/exposure_window_join/service.py` | `tests/test_exposure_window_join.py` |
| M5 | `srm_chisq_monitor` | 纯标准库不完全伽马卡方拟合优度 SRM 检验、零曝光与空实验组安全兜底 | `src/ortho_layer_breaker/srm_chisq_monitor/contracts.py`、`src/ortho_layer_breaker/srm_chisq_monitor/chisq_goodness_evaluator.py`、`src/ortho_layer_breaker/srm_chisq_monitor/service.py` | `tests/test_srm_chisq_monitor.py` |
| M6 | `circuit_rollback_switch` | SQLite WAL 持久化 SRM 自动熔断状态机、冷却期守卫与实验层回切执行 | `src/ortho_layer_breaker/circuit_rollback_switch/contracts.py`、`src/ortho_layer_breaker/circuit_rollback_switch/breaker_state_machine.py`、`src/ortho_layer_breaker/circuit_rollback_switch/service.py` | `tests/test_circuit_rollback_switch.py` |
| M7 | `exp_verdict_ledger` | 分流决策单幂等落盘、SHA-256 哈希链熔断审计与跨层健康汇总 | `src/ortho_layer_breaker/exp_verdict_ledger/contracts.py`、`src/ortho_layer_breaker/exp_verdict_ledger/verdict_audit_store.py`、`src/ortho_layer_breaker/exp_verdict_ledger/service.py` | `tests/test_exp_verdict_ledger.py` |
| M8 | `exclusive_ticket` | 同请求唯一互斥实验决策单、逐层冲突裁定、实验撤回墓碑、晚到记录筛查、幂等重试与墓碑安全补算 | `src/ortho_layer_breaker/exclusive_ticket/contracts.py`、`src/ortho_layer_breaker/exclusive_ticket/arbiter.py`、`src/ortho_layer_breaker/exclusive_ticket/ticket_store.py`、`src/ortho_layer_breaker/exclusive_ticket/service.py` | `tests/test_exclusive_ticket.py` |

## 深度登记表

| 编号 | 陷阱类别 | 防护机制 | 处理位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| TRAP-23 | 归因时间窗边界双计 | 严格执行半开区间 `[expose_ts, expose_ts + attr_window_sec)`，精确起点计入、精确终点排斥，消除相邻窗口边界重复归因 | `src/ortho_layer_breaker/exposure_window_join/window_attribution_joiner.py:19` | `tests/test_exposure_window_join.py::TestExposureWindowJoin::test_trap_23_half_open_window_exact_boundaries` |
| TRAP-25 | 实验层生效排期重叠冲突 | 在 SQLite WAL 写事务内校验同层活跃/已排期版本的半开区间重叠，允许首尾紧邻切换并拒绝任意交集发布 | `src/ortho_layer_breaker/layer_config_registry/version_schedule_guard.py:119` | `tests/test_layer_config_registry.py::TestLayerConfigRegistry::test_trap_25_schedule_overlap_rejected_and_abutting_allowed` |
| TRAP-26 | 并发发布陈旧版本覆盖 | 通过 `expected_version` 乐观锁 CAS 校验，拒绝基于旧版本号的陈旧配置发布并抛出 `StaleVersionConflictError` | `src/ortho_layer_breaker/layer_config_registry/version_schedule_guard.py:145` | `tests/test_layer_config_registry.py::TestLayerConfigRegistry::test_trap_26_optimistic_lock_rejects_stale_publish` |
| TRAP-31 | 对数权重指数溢出与下溢 | 分桶权重归一化采用最大值平移的 log-sum-exp 稳定实现，使 `+1200/-1200` 极端对数权重始终输出有限概率分布 | `src/ortho_layer_breaker/ortho_hash_bucketer/salted_hash_allocator.py:32` | `tests/test_ortho_hash_bucketer.py::TestOrthoHashBucketer::test_trap_31_log_sum_exp_extreme_logits_stable` |
| TRAP-42 | 先点击后曝光与未来转化穿越 | 通过二分定位最后因果曝光强制 `event_ts >= expose_ts`，并按水位 `cutoff_ts` 剔除未来曝光与未来转化事件 | `src/ortho_layer_breaker/exposure_window_join/window_attribution_joiner.py:28` | `tests/test_exposure_window_join.py::TestExposureWindowJoin::test_trap_42_rejects_pre_exposure_and_future_cutoff_leakage` |
| TRAP-43 | 零曝光组与全零流量指标除零崩溃 | 卡方 SRM 检测对空配置、全零流量返回有限安全状态，对预期正权重但零曝光实验组无 NaN/除零并标记 `CRITICAL_ZERO_EXPOSURE` | `src/ortho_layer_breaker/srm_chisq_monitor/chisq_goodness_evaluator.py:80` | `tests/test_srm_chisq_monitor.py::TestSrmChisqMonitor::test_trap_43_zero_exposure_arm_flagged_without_nan` `tests/test_srm_chisq_monitor.py::TestSrmChisqMonitor::test_trap_43_zero_traffic_and_empty_config_safe_defaults` |
| TRAP-54 | 配置更新或熔断回切后分桶缓存陈旧 | 分桶缓存以 `(layer_id, unit_id, config_hash)` 建键并在 `sync_layer_hash` 检测到摘要变更时整层驱逐旧缓存，确保回切实时生效 | `src/ortho_layer_breaker/ortho_hash_bucketer/salted_hash_allocator.py:88` | `tests/test_ortho_hash_bucketer.py::TestOrthoHashBucketer::test_trap_54_config_hash_cache_invalidation_on_version_update` `tests/test_ortho_hash_bucketer.py::TestOrthoHashBucketer::test_trap_54_cache_invalidation_on_circuit_rollback` |
| TRAP-55 | 逐层分桶放行互斥实验 | 在逐层命中后以 `ExclusivityRule.max_coexisting` 组装唯一互斥决策单，按「撤回墓碑 > 已有曝光保留 > 未曝光兼容改投 > 覆盖值保留/抑制」顺序裁定，保证同请求不共存互斥臂 | `src/ortho_layer_breaker/exclusive_ticket/arbiter.py:187` | `tests/test_exclusive_ticket.py::TestExclusiveTicketService::test_rule_suppresses_lower_coverage_when_no_replacement` `tests/test_exclusive_ticket.py::TestExclusiveTicketService::test_existing_exposure_preserved_over_coverage` `tests/test_exclusive_ticket.py::TestExclusiveTicketService::test_compatible_replacement_retains_more_experiments` |
| TRAP-56 | 撤回实验被晚到记录或补算复活 | 撤回写入 `experiment_withdrawals` 不可变墓碑；晚到记录先比对墓碑，凡命中撤回实验一律拒绝；补算不覆盖既有决策单且强制排除墓碑，撤回不可恢复 | `src/ortho_layer_breaker/exclusive_ticket/arbiter.py:317` | `tests/test_exclusive_ticket.py::TestExclusiveTicketService::test_late_record_naming_withdrawn_experiment_is_rejected` `tests/test_exclusive_ticket.py::TestExclusiveTicketService::test_withdrawn_experiment_never_enters_later_tickets` `tests/test_exclusive_ticket.py::TestExclusiveTicketService::test_backfill_never_restores_withdrawn_and_never_rewrites_existing` |
| TRAP-57 | 相同请求重试生成第二份决策单 | `request_id` 在 `exclusive_decision_tickets` 上唯一，重试命中既有单直接返回原 `ticket_version` 与臂组合；身份摘要不一致则抛 `REPLAY_IDENTITY_CONFLICT` | `src/ortho_layer_breaker/exclusive_ticket/ticket_store.py:182` | `tests/test_exclusive_ticket.py::TestExclusiveTicketService::test_same_request_retry_reuses_single_ticket_version_and_combination` `tests/test_exclusive_ticket.py::TestExclusiveTicketService::test_replay_with_different_unit_identity_is_rejected` |

## 跨模块状态传播验证

1. `srm_chisq_monitor`（M5）检测到实验层流量比例失配或零曝光异常；
2. `circuit_rollback_switch`（M6）在 SQLite WAL 持久化 `TRIPPED_FALLBACK` 状态，并调用 `layer_config_registry`（M1）原子发布新的兜底对照组版本与全新 `config_hash`；
3. `ortho_hash_bucketer`（M2）在后续在线请求中感知新 `config_hash`，立即失效旧缓存并将流量切换至兜底对照组；
4. `exp_verdict_ledger`（M7）同时留存哈希链熔断切换记录与熔断态分流决策单，端到端由 `tests/test_e2e_breaker.py` 覆盖验证；
5. `exclusive_ticket`（M8）消费 M2 的逐层分桶结果与 M1 的层版本，组装同请求唯一互斥决策单：命中互斥规则的臂按「已曝光保留 → 兼容改投 → 覆盖值」裁定，撤回墓碑（`experiment_withdrawals`）绝对排除，重试与补算均不可复活，端到端由 `tests/test_e2e_breaker.py::TestE2EOrthoLayerBreaker::test_cli_exclusive_scenario_resolves_conflicts_and_tombstones` 覆盖验证。
