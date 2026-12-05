> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# ortho_layer_breaker

搜推正交分层 A/B 实验哈希分桶、SRM 流量失配检测与自动熔断回切服务（Python 3.11 纯标准库后端）。

## 业务目标

面向搜索与推荐在线多阶段链路（多路召回、精排打分、多样性重排），接收在线流量请求与正交实验层分桶配置版本，产出无流量污染的实验分流决策单与 SRM 熔断切换记录：

- **互斥实验决策单**：同一请求在多层正交实验中逐层独立命中，若命中互斥规则内不可共存的实验臂，则在单份决策单内逐层裁定（保留已有曝光 / 改投同层兼容未曝光臂 / 抑制低覆盖臂），确保同一请求不会同时放行互斥实验。
- **正交层版本治理**：SQLite WAL 持久化实验层配置版本，强校验生效时间窗半开区间 `[effective_from, effective_to)` 不重叠与乐观锁版本递增，阻止并发陈旧发布覆盖。
- **加盐正交哈希分桶**：各实验层独立加盐 SHA-256 哈希映射，采用 log-sum-exp 数值稳定权重归一化，并以 `config_hash` 为键实时失效分桶缓存。
- **无泄漏定向过滤**：在分桶前完成平台、地域、场景、客户端语义版本与确定性 holdout 判定，拒绝引用曝光后结果字段。
- **因果归因窗口关联**：严格执行半开归因窗 `[expose_ts, expose_ts + attr_window_sec)` 与截止水位 `cutoff_ts` 校验，阻断先点击后曝光及未来转化穿越。
- **SRM 卡方检测与自动回切**：纯标准库不完全伽马函数精确计算多自由度卡方检验 p 值，零曝光与空实验组安全处理；检测到显著流量比例失配时自动触发熔断开关，将活跃实验层原子回切至对照兜底组，并写入哈希链审计账本。

## 目录结构

- `src/ortho_layer_breaker/core/`：SQLite WAL 事务连接池、原子 JSON 清单写入与领域异常定义
- `src/ortho_layer_breaker/layer_config_registry/`：正交实验层配置版本库与生效时间窗/乐观锁守卫
- `src/ortho_layer_breaker/ortho_hash_bucketer/`：加盐正交哈希分桶器、log-sum-exp 权重计算与 `config_hash` 缓存失效
- `src/ortho_layer_breaker/audience_targeting/`：分桶前受众定向规则与确定性 holdout 评估
- `src/ortho_layer_breaker/exposure_window_join/`：半开归因窗口关联与未来事件泄漏阻断
- `src/ortho_layer_breaker/srm_chisq_monitor/`：卡方拟合优度 SRM 检测与零曝光安全兜底
- `src/ortho_layer_breaker/circuit_rollback_switch/`：SRM 熔断状态机与实验层自动回切执行器
- `src/ortho_layer_breaker/exp_verdict_ledger/`：分流决策单与哈希链熔断审计账本
- `src/ortho_layer_breaker/exclusive_ticket/`：多层互斥实验决策单组装、逐层冲突裁定、实验撤回墓碑与幂等重试/补算守卫
- `src/ortho_layer_breaker/cli.py`：命令行工具（`demo` / `degraded` / `exclusive-demo` / `publish-layer` / `route` / `exclusive-route` / `check-srm` / `verdicts` / `withdraw-experiment` / `exclusive-ticket`）
- `src/ortho_layer_breaker/api.py`：基于 `ThreadingHTTPServer` 的纯标准库 JSON HTTP API
- `configs/ortho_layers.json`：默认三层正交实验引导配置（召回层 / 精排层 / 重排层）
- `sample_data/`：正常流量、SRM 失配回切与降级异常夹具
- `docs/SPEC.md`、`docs/DEPTH.md`：契约规范与技术深度登记表

## 快速运行

仅依赖 Python 3.11 标准库，无需安装任何第三方依赖。

### 1. 运行端到端演示与降级校验

```bash
PYTHONPATH=src python3 -m ortho_layer_breaker.cli demo
PYTHONPATH=src python3 -m ortho_layer_breaker.cli degraded
PYTHONPATH=src python3 -m ortho_layer_breaker.cli exclusive-demo
```

### 2. 启动 HTTP 服务

```bash
PYTHONPATH=src python3 -m ortho_layer_breaker.api --host 0.0.0.0 --port 8000
```

或通过 Docker Compose 启动（默认宿主机端口 `18216`）：

```bash
docker compose up --build -d
curl http://127.0.0.1:18216/healthz
curl http://127.0.0.1:18216/routes
```

### 3. 运行全量单元测试与端到端测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```
