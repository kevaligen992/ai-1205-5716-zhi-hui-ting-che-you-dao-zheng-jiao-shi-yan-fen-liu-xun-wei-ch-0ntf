# 架构与核心设计 · parking_ab_arbiter · 智慧停车诱导正交实验分流与寻位超时熔断系统

- **运行栈**：Python 3.11 标准库（CLI + HTTP JSON API + SQLite WAL）
- **核心机制**：面向商圈车位推荐与动态价格诱导请求，提供三正交实验层调度（车位排序、诱导定价、充电优先）、SHA-256 独立加盐与最大余额法流量槽守恒、LogSumExp 数值稳定 SRM 检验、Welford 防抵消在线队列均值/方差监控与防穿越 CUPED 评估，并在入口排队超时飙升时触发熔断回切基线及跨模块 `(edition_id, config_hash)` 缓存失效联动。
- **业务场景**：搜推实验工程师与交通调度运维验证正交分层无偏分流、小流量与高偏移量指标稳健评估，以及车库入口拥堵时的确定性熔断回切。

## 子系统与模块边界

| 子系统 | 核心职责 | 核心源码 | 单元测试 |
| --- | --- | --- | --- |
| `正交实验层路由与重叠规则仲裁` | 解析半开时间窗并按确定性优先级仲裁车库重叠覆写规则 | `src/parking_ab_arbiter/lot_layer_router/orthogonal_router.py` `src/parking_ab_arbiter/lot_layer_router/service.py` | `tests/test_lot_layer_router.py` |
| `车主加盐分桶与槽位守恒` | 计算确定性 SHA-256 盐哈希槽位并用最大余额法分配整数配额 | `src/parking_ab_arbiter/driver_salt_bucketer/salt_bucketer.py` `src/parking_ab_arbiter/driver_salt_bucketer/service.py` | `tests/test_driver_salt_bucketer.py` |
| `数值稳定 SRM 样本比例检验` | 对极端对数几率与桶观测计数执行 LogSumExp 与卡方/二项检验 | `src/parking_ab_arbiter/parking_srm_checker/srm_chi2.py` `src/parking_ab_arbiter/parking_srm_checker/service.py` | `tests/test_parking_srm_checker.py` |
| `入口排队超时熔断器` | 单趟 Welford 统计排队时延与超时率，按迟滞状态机回切基线 | `src/parking_ab_arbiter/queue_jam_breaker/jam_breaker.py` `src/parking_ab_arbiter/queue_jam_breaker/service.py` | `tests/test_queue_jam_breaker.py` |
| `Welford 稳健 CUPED 评估器` | 仅基于实验前窗口拟合 theta 并安全处理空桶与零转化样本 | `src/parking_ab_arbiter/occupancy_cuped_eval/cuped_evaluator.py` `src/parking_ab_arbiter/occupancy_cuped_eval/service.py` | `tests/test_occupancy_cuped_eval.py` |
| `实验版本 WAL 注册与环检测` | 校验实验层依赖 DAG 无环、持久化版本快照与乐观锁更新 | `src/parking_ab_arbiter/parking_exp_registry/exp_wal.py` `src/parking_ab_arbiter/parking_exp_registry/service.py` | `tests/test_parking_exp_registry.py` |
| `不可变分流裁决与熔断账本` | 幂等写入分流裁决、熔断事件与审计摘要并输出对账快照 | `src/parking_ab_arbiter/parking_ab_ledger/ab_journal.py` `src/parking_ab_arbiter/parking_ab_ledger/service.py` | `tests/test_parking_ab_ledger.py` |

## 关键工程约束与不变量

| 约束编号 | 边界场景与工程实现 | 实现位置 | 回归测试 |
| --- | --- | --- | --- |
| INV-01 | 同一车库同时命中商圈与车库两级覆写规则：按 `(-priority_tier, -specificity_score, rule_id)` 确定性仲裁并记录被替代规则 | `src/parking_ab_arbiter/lot_layer_router/orthogonal_router.py:66` | `tests/test_lot_layer_router.py::TestLotLayerRouter::test_override_priority_order_invariant` |
| INV-02 | 车位排序早高峰与平峰切换边界时刻 `ts=end_ts`：严格采用半开区间 `[start_ts, end_ts)` 判定并显式拒绝重叠时间窗 | `src/parking_ab_arbiter/lot_layer_router/orthogonal_router.py:22` | `tests/test_lot_layer_router.py::TestLotLayerRouter::test_half_open_window_boundary_exclusive_end` |
| INV-03 | 三等分权重 `1/3` 映射到 `1000` 或 `97` 个流量槽：采用 Decimal 精确配额 + Hamilton 最大余额法补齐余数，强制守恒 `sum == total_slots` | `src/parking_ab_arbiter/driver_salt_bucketer/salt_bucketer.py:23` | `tests/test_driver_salt_bucketer.py::TestDriverSaltBucketer::test_hamilton_largest_remainder_conserves_total_slots` |
| INV-04 | SRM 预期对数几率达 `±500` 或大样本二项阶乘：最大值平移 LogSumExp 与 `lgamma` 对数空间二项/不完全伽马求解 | `src/parking_ab_arbiter/parking_srm_checker/srm_chi2.py:13` | `tests/test_parking_srm_checker.py::TestParkingSrmChecker::test_logsumexp_and_softmax_extreme_logits_no_overflow` |
| INV-05 | 车库排队耗时基准偏移达 `1e5+delta` 或特征恒定零方差：单趟 Welford 中心化二元归约，`eps` 置入 `sqrt(var + eps)` 内并兜底零方差 | `src/parking_ab_arbiter/occupancy_cuped_eval/cuped_evaluator.py:18` | `tests/test_occupancy_cuped_eval.py::TestOccupancyCupedEval::test_welford_bivariate_high_offset_vs_decimal_oracle` |
| INV-06 | 实验后周期或未来时间戳样本误混入 CUPED 协变量拟合：强制仅筛选 `period == "pre"` 且 `ts < experiment_start_ts` 拟合冻结 `theta` | `src/parking_ab_arbiter/occupancy_cuped_eval/cuped_evaluator.py:68` | `tests/test_occupancy_cuped_eval.py::TestOccupancyCupedEval::test_cuped_no_post_treatment_or_future_leakage` |
| INV-07 | 冷门时段出现空桶或零转化率实验分桶：显式区分 `EMPTY_CONTROL_OR_TREATMENT` 与 `ZERO_CONVERSION_BUCKET` 状态码 | `src/parking_ab_arbiter/occupancy_cuped_eval/cuped_evaluator.py:122` | `tests/test_occupancy_cuped_eval.py::TestOccupancyCupedEval::test_zero_conversion_and_constant_covariate_safe_degradation` |
| INV-08 | 实验层依赖成环或熔断触发后下游仍复用旧分流/CUPED缓存：三色 DFS 检测层间依赖环；熔断更新 `(edition_id, config_hash)` 并同步清空三模块缓存 | `src/parking_ab_arbiter/parking_exp_registry/exp_wal.py:26` | `tests/test_e2e_pipeline.py::TestEndToEndPipeline::test_degraded_jam_surge_cross_module_propagation` |
| INV-09 | 单库寻位超时仅命中一层时全层统切基线会误伤无关正交实验：超时变体唯一归因单层时仅封源层及 `depends_on` 反向传递下游闭包（`LAYER_SCOPED`），跨层/未知变体无法独立归因时回切整库基线（`GARAGE_WIDE`） | `src/parking_ab_arbiter/queue_jam_breaker/jam_breaker.py:126` | `tests/test_layered_breaker_recovery.py::TestLayerAttributionAndBlastRadius` |
| INV-10 | 服务中断后熔断器失忆或永久锁死：每车库 `CLOSED/OPEN/HALF_OPEN` 状态、绝对 `tripped_at` 冷却锚点与爆炸半径持久化至 SQLite WAL，重建服务按库续接冷却并保持密封直至满足恢复条件 | `src/parking_ab_arbiter/queue_jam_breaker/breaker_state_store.py:18` | `tests/test_layered_breaker_recovery.py::TestDurableRecoveryAndMultiGarageIsolation::test_breaker_runtime_persists_and_resumes_cooldown_after_restart` |
| INV-11 | 多车库并发熔断下恢复一个车库连坐解封其他车库：版本快照按车库保存独立覆盖，局部恢复只移除该车库覆盖并保留仍熔断车库，回读接口输出各层生效策略与熔断版次 | `src/parking_ab_arbiter/parking_exp_registry/service.py:113` | `tests/test_layered_breaker_recovery.py::TestDurableRecoveryAndMultiGarageIsolation::test_recovering_one_garage_does_not_unseal_other_tripped_garages` |
