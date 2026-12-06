> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# parking_ab_arbiter · 智慧停车诱导正交实验分流与寻位超时熔断系统

`parking_ab_arbiter` 是一个基于 **Python 3.11 纯标准库** 构建的智慧停车引导搜推实验仲裁引擎（无第三方包依赖，支持离线纯 CPU 与 `linux/arm64` / `linux/amd64` 容器部署）。

系统处理车主商圈车位推荐请求在多正交实验层间的确定性无偏分流、样本比例失衡检验（SRM）、高偏移时延指标的抗抵消 CUPED 评估，并在车库入口排队超时飙升时触发熔断回切基线，同步将 `(edition_id, config_hash)` 缓存失效指令传播至所有下游模块。

## 子包架构

```text
src/parking_ab_arbiter/
├── core/                   # SQLite WAL 事务、原子 JSON 写入与只读路径 temp 回退
├── parking_exp_registry/   # M6 实验版本 WAL 注册、乐观锁与三色 DFS 环检测
├── lot_layer_router/       # M1 正交实验层半开时间窗 [start, end) 与优先级覆写仲裁
├── driver_salt_bucketer/   # M2 SHA-256 独立加盐分桶与 Hamilton 最大余额槽位守恒
├── parking_srm_checker/    # M3 LogSumExp 稳定概率归一化、Pearson 卡方与二项 SRM 检验
├── queue_jam_breaker/      # M4 Welford 在线队列监控、分层归因熔断与 SQLite WAL 崩溃续接
├── occupancy_cuped_eval/   # M5 Welford 二元 CUPED 拟合（严禁后周期/未来数据穿越）
├── parking_ab_ledger/      # M7 不可变幂等分流裁决与熔断事件审计账本
├── pipeline.py             # 跨模块编排与缓存失效传播协调器
├── cli.py                  # 结构化 CLI 子命令 (demo / degraded / route / srm / ledger / readback / serve)
└── server.py               # ThreadingHTTPServer 纯 JSON API (/healthz, /routes, /api/v1/parking/...)
```

## 分层熔断与异常恢复语义

- **精准熔断（`LAYER_SCOPED`）**：单库寻位超时全部可唯一归因到一个正交层时，只封源层及沿 `depends_on` 反向可达的传递下游闭包，无关正交层与无关车库继续实验，避免全层统切基线误伤。
- **整库回切（`GARAGE_WIDE`）**：超时跨多层、出现未知变体或无超时证据、无法单层独立归因时，该车库全部层回切基线，杜绝残留旧层结论。
- **崩溃续接**：每车库 `CLOSED/OPEN/HALF_OPEN` 状态、绝对冷却锚点 `tripped_at` 与爆炸半径持久化在 SQLite WAL；服务重建后按库水合，冷却窗口内不提前解封，也不会失忆锁死。
- **多车库局部解封**：各车库覆盖独立保存在版本快照中，一个车库恢复只移除其自身覆盖，仍熔断的车库保持密封（状态码 `BREAKER_PARTIAL_RECOVERY`），不连坐。

## 快速运行

### 1. 运行全量单元测试（63 条测试）

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

### 2. 运行 CLI 正常与退化熔断演示

```bash
# 正常正交分流、SRM 均衡通过与 CUPED 方差缩减演示
PYTHONPATH=src python3 -m parking_ab_arbiter.cli demo

# 模拟车库入口排队超时飙升 -> 熔断回切基线 -> 跨模块缓存刷新 -> SRM 告警与零转化安全退化
PYTHONPATH=src python3 -m parking_ab_arbiter.cli degraded
```

### 3. 启动纯 JSON HTTP 服务或 Docker Compose

```bash
# 本地启动（默认监听 8000）
PYTHONPATH=src python3 -m parking_ab_arbiter.server --host 0.0.0.0 --port 8000

# Docker Compose 一键构建启动（宿主机映射端口 18616 -> 容器端口 8000）
docker compose up --build
```

## HTTP API 端点索引

- `GET /healthz`：健康检查与当前激活 `edition_id` / `config_hash` / 熔断状态
- `GET /routes`：机器可读端点目录
- `GET /api/v1/parking/registry/editions`：查询 WAL 实验版本历史
- `GET /api/v1/parking/breaker/readback?garage_id=...`：回读各层生效策略（实验/基线）、熔断范围与当前熔断版次 `(edition_id, version, config_hash)`
- `GET /api/v1/parking/ledger/records`：查询裁决账本、熔断事件与对账快照
- `POST /api/v1/parking/route`：执行正交实验层路由与加盐分桶裁决
- `POST /api/v1/parking/bucket`：直接验证指定层权重槽表分配与车主分桶
- `POST /api/v1/parking/srm/check`：执行 SRM 卡方与 LogSumExp 检验
- `POST /api/v1/parking/breaker/evaluate`：注入闸机排队遥测并评估熔断传播
- `POST /api/v1/parking/cuped/evaluate`：执行防穿越 CUPED 实验指标对比
- `POST /api/v1/parking/pipeline/run`：基于 `sample_data/` 执行正常全链路
- `POST /api/v1/parking/pipeline/degraded`：基于 `sample_data/` 执行拥堵熔断回切全链路

更多数学契约与陷阱验证详见 [docs/SPEC.md](docs/SPEC.md)。
