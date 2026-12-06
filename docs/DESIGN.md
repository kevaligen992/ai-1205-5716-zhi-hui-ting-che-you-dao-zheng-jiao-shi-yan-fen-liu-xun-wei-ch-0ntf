# 系统设计文档 · 智慧停车诱导正交实验分流与寻位超时熔断（`parking_ab_arbiter`）

## 1. 系统定位与架构概览

- 领域：AI/ML - 搜索与推荐
- 核心机制：面向商圈车位推荐与动态价格诱导请求，提供三正交实验层调度（车位排序、诱导定价、充电优先）、SHA-256 独立加盐与最大余额法流量槽守恒、LogSumExp 数值稳定 SRM 检验、Welford 防抵消在线队列均值/方差监控与防穿越 CUPED 评估，并在入口排队超时飙升时触发熔断回切基线及跨模块 `(edition_id, config_hash)` 缓存失效联动。
- 使用者与场景：搜推实验工程师与交通调度运维验证正交分层无偏分流、小流量与高偏移量指标稳健评估，以及车库入口拥堵时的确定性熔断回切。
- **业务对象与输出**：对象：车主商圈车位推荐流量请求与正交实验层分桶及入口拥堵护栏；结果：确定性零污染分流裁决单与排队超时飙升自动熔断回切单
- **运行与存储基线**：零第三方运行时依赖；持久化采用本地 SQLite WAL 事务与原子 JSON 快照写入，支持只读目录挂载下自动回退临时运行目录。

## 2. 子系统职责与模块边界

各功能子系统采用物理子包隔离，仅通过公开契约（`contracts.py` / `service.py` / `__init__.py`）交互，模块依赖保持严格有向无环图（DAG）。

| 子系统 | 核心职责 | 调用入口 | 关键源码 | 对应测试 |
| --- | --- | --- | --- | --- |
| 正交实验层路由与重叠规则仲裁 | 解析半开时间窗并按确定性优先级仲裁车库重叠覆写规则 | `POST /api/v1/parking/route` | `src/parking_ab_arbiter/lot_layer_router/orthogonal_router.py` `src/parking_ab_arbiter/lot_layer_router/service.py` | `tests/test_lot_layer_router.py` |
| 车主加盐分桶与槽位守恒 | 计算确定性 SHA-256 盐哈希槽位并用最大余额法分配整数配额 | `POST /api/v1/parking/bucket` | `src/parking_ab_arbiter/driver_salt_bucketer/salt_bucketer.py` `src/parking_ab_arbiter/driver_salt_bucketer/service.py` | `tests/test_driver_salt_bucketer.py` |
| 数值稳定 SRM 样本比例检验 | 对极端对数几率与桶观测计数执行 LogSumExp 与卡方/二项检验 | `POST /api/v1/parking/srm/check` | `src/parking_ab_arbiter/parking_srm_checker/srm_chi2.py` `src/parking_ab_arbiter/parking_srm_checker/service.py` | `tests/test_parking_srm_checker.py` |
| 入口排队超时熔断器 | 单趟 Welford 统计排队时延与超时率，按迟滞状态机回切基线 | `POST /api/v1/parking/breaker/evaluate` | `src/parking_ab_arbiter/queue_jam_breaker/jam_breaker.py` `src/parking_ab_arbiter/queue_jam_breaker/service.py` | `tests/test_queue_jam_breaker.py` |
| Welford 稳健 CUPED 评估器 | 仅基于实验前窗口拟合 theta 并安全处理空桶与零转化样本 | `POST /api/v1/parking/cuped/evaluate` | `src/parking_ab_arbiter/occupancy_cuped_eval/cuped_evaluator.py` `src/parking_ab_arbiter/occupancy_cuped_eval/service.py` | `tests/test_occupancy_cuped_eval.py` |
| 实验版本 WAL 注册与环检测 | 校验实验层依赖 DAG 无环、持久化版本快照与乐观锁更新 | `GET /api/v1/parking/registry/editions` | `src/parking_ab_arbiter/parking_exp_registry/exp_wal.py` `src/parking_ab_arbiter/parking_exp_registry/service.py` | `tests/test_parking_exp_registry.py` |
| 不可变分流裁决与熔断账本 | 幂等写入分流裁决、熔断事件与审计摘要并输出对账快照 | `GET /api/v1/parking/ledger/records` | `src/parking_ab_arbiter/parking_ab_ledger/ab_journal.py` `src/parking_ab_arbiter/parking_ab_ledger/service.py` | `tests/test_parking_ab_ledger.py` |

## 3. 边界条件与可靠性设计

下表汇总系统在数值计算、时间窗口、并发版本、数据隔离及状态同步等关键边界上的工程保护策略：

| 边界场景 | 异常风险与背景 | 工程实现方案 | 代码位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| 规则优先级冲突仲裁 | 同一车库同时命中商圈与车库两级覆写规则；直觉处理易导致：按代码/配置输入顺序覆盖导致裁决随规则顺序漂移 | 按 `(-priority_tier, -specificity_score, rule_id)` 确定性仲裁并记录被替代规则 | `src/parking_ab_arbiter/lot_layer_router/orthogonal_router.py:66` | `tests/test_lot_layer_router.py::TestLotLayerRouter::test_override_priority_order_invariant` |
| 半开时间与数值区间边界 (车位排序早高峰与平峰切换边界时刻 `ts=end_ts`) | 采用闭区间 `[start, end]` 导致边界请求重复命中或漏判 | 严格采用半开区间 `[start_ts, end_ts)` 判定并显式拒绝重叠时间窗 | `src/parking_ab_arbiter/lot_layer_router/orthogonal_router.py:22` | `tests/test_lot_layer_router.py::TestLotLayerRouter::test_half_open_window_boundary_exclusive_end` |
| 离散配额舍入守恒分配 | 三等分权重 `1/3` 映射到 `1000` 或 `97` 个流量槽；直觉处理易导致：各桶直接四舍五入后总槽位数偏离目标总量 | 采用 Decimal 精确配额 + Hamilton 最大余额法补齐余数，强制守恒 `sum == total_slots` | `src/parking_ab_arbiter/driver_salt_bucketer/salt_bucketer.py:23` | `tests/test_driver_salt_bucketer.py::TestDriverSaltBucketer::test_hamilton_largest_remainder_conserves_total_slots` |
| 极端得分数值溢出稳定性 | SRM 预期对数几率达 `±500` 或大样本二项阶乘；直觉处理易导致：直接 `math.exp(500)` 溢出抛 `OverflowError` 或阶乘爆炸 | 最大值平移 LogSumExp 与 `lgamma` 对数空间二项/不完全伽马求解 | `src/parking_ab_arbiter/parking_srm_checker/srm_chi2.py:13` | `tests/test_parking_srm_checker.py::TestParkingSrmChecker::test_logsumexp_and_softmax_extreme_logits_no_overflow` |
| 单趟方差归约与零方差保护 | 车库排队耗时基准偏移达 `1e5+delta` 或特征恒定零方差；直觉处理易导致：`E[x^2]-E[x]^2` 出现负方差 `NaN` 或常数切片除零崩溃 | 单趟 Welford 中心化二元归约，`eps` 置入 `sqrt(var + eps)` 内并兜底零方差 | `src/parking_ab_arbiter/occupancy_cuped_eval/cuped_evaluator.py:18` | `tests/test_occupancy_cuped_eval.py::TestOccupancyCupedEval::test_welford_bivariate_high_offset_vs_decimal_oracle` |
| 时序防穿越与折外隔离 | 实验后周期或未来时间戳样本误混入 CUPED 协变量拟合；直觉处理易导致：全量直接算 `theta` 与均值，测试期样本改动训练集特征 | 强制仅筛选 `period == "pre"` 且 `ts < experiment_start_ts` 拟合冻结 `theta` | `src/parking_ab_arbiter/occupancy_cuped_eval/cuped_evaluator.py:68` | `tests/test_occupancy_cuped_eval.py::TestOccupancyCupedEval::test_cuped_no_post_treatment_or_future_leakage` |
| 空集与零正样本安全评测 | 冷门时段出现空桶或零转化率实验分桶；直觉处理易导致：计算转化率提升或方差缩减比时触发 `0/0` 异常或输出 `NaN` | 显式区分 `EMPTY_CONTROL_OR_TREATMENT` 与 `ZERO_CONVERSION_BUCKET` 状态码 | `src/parking_ab_arbiter/occupancy_cuped_eval/cuped_evaluator.py:122` | `tests/test_occupancy_cuped_eval.py::TestOccupancyCupedEval::test_zero_conversion_and_constant_covariate_safe_degradation` |
| 版本与参数变更缓存自动失效 | 实验层依赖成环或熔断触发后下游仍复用旧分流/CUPED缓存；直觉处理易导致：熔断回切后因旧缓存命中继续把车主分流到故障实验组 | 三色 DFS 检测层间依赖环；熔断更新 `(edition_id, config_hash)` 并同步清空三模块缓存 | `src/parking_ab_arbiter/parking_exp_registry/exp_wal.py:26` | `tests/test_e2e_pipeline.py::TestEndToEndPipeline::test_degraded_jam_surge_cross_module_propagation` |
| 单库超时的分层归因与爆炸半径 | 单库寻位超时仅命中一层时全层统切基线会压住策略叠加却误伤无关正交实验；沿依赖链精准熔断缩小影响面却可能残留旧层结论；直觉处理易导致：要么全库实验被一刀切，要么下游继续消费故障层旧结论 | 超时变体可唯一归因单层时只封源层及反向依赖闭包（`LAYER_SCOPED`）；跨层或未知变体无法独立归因时回切整库基线（`GARAGE_WIDE`），每层裁决带 `breaker_scope` 与源层标记 | `src/parking_ab_arbiter/queue_jam_breaker/jam_breaker.py:126` | `tests/test_layered_breaker_recovery.py::TestLayerAttributionAndBlastRadius` |
| 熔断状态崩溃续接与多车库局部解封 | 服务中断后熔断器失忆重新放行故障变体，或冷却计时丢失导致永久锁死；多车库并发熔断下整库恢复会连坐解封仍拥堵车库；直觉处理易导致：内存态状态机重启归零、多车库覆盖互相覆盖 | 每车库状态机与绝对冷却锚点持久化至 SQLite WAL 并在启动时水合；版本快照按车库保存独立 `GarageBreakerOverlay`，局部恢复只删该车库覆盖；提供只读回读接口输出各层生效策略与熔断版次 | `src/parking_ab_arbiter/queue_jam_breaker/breaker_state_store.py:18` `src/parking_ab_arbiter/parking_exp_registry/service.py:113` | `tests/test_layered_breaker_recovery.py::TestDurableRecoveryAndMultiGarageIsolation` |

## 4. 核心不变式与一致性约束

- 槽位守恒不变量：任意正数权重向量经过 Hamilton 最大余额法分配后，各变体槽位数之和精确等于 `total_slots`，且所有区间 `[start_slot, end_slot)` 连续无重叠。
- 数值精度对账：LogSumExp 误差相对 50 位精度 `Decimal` 参考值 `< 1e-9`；高偏移 Welford 均值/方差/协方差相对 `Decimal` 双趟参考值 `< 1e-10`；`df=2` 卡方生存函数相对闭式解 `exp(-x/2)` 误差 `< 1e-10`。
- 防穿越不变量：修改任何 `period == "post"` 或 `ts >= experiment_start_ts` 的样本，拟合得到的 `theta` 与 `pre_mean_x` 逐位不变。
- 跨模块熔断传播：当 `queue_jam_breaker` 触发 `OPEN` 状态时，`parking_exp_registry` 生成新 `(edition_id, config_hash)` 并在同一事务链上清空 `lot_layer_router`、`driver_salt_bucketer` 与 `occupancy_cuped_eval` 缓存，受影响车库后续请求 100% 路由至基线并记入 `parking_ab_ledger`。
- 分层熔断归因不变量：单层可独立归因时熔断集合恒等于 `{源层} ∪ 反向依赖闭包`，该集合外的正交层在同一车库仍按窗口实验分流；无法独立归因时熔断集合恒等于该车库全部层。路由缓存键包含熔断范围签名，层熔断裁决不可能命中熔断前缓存。
- 崩溃续接与多车库隔离不变量：重建服务后每车库状态与 `tripped_at` 冷却锚点逐位恢复，冷却窗口内健康遥测不得提前解封；多车库覆盖在版本快照中按车库独立存储，任一车库恢复不得改变其他仍熔断车库的覆盖。
- 回读一致性不变量：`readback_layer_strategies` 与 HTTP `GET /api/v1/parking/breaker/readback` 直接派生自当前生效版本快照，输出的 `(edition_id, version, config_hash)` 与路由、分桶实际使用的缓存键完全一致。

## 5. 运行边界与非目标范围

- 当前版本基于 Python 3.11 纯标准库 CPU 单机进程运行，不包含分布式多节点共识协议（如 Raft）及硬件级 GPU 核函数。
