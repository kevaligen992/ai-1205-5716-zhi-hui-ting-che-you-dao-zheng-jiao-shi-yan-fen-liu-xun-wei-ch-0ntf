# 技术规格与数学契约 (`docs/SPEC.md`)

本文档定义 `parking_ab_arbiter` 七个独立领域子包的数据结构契约、核心数学公式、数值容限、缓存失效键规范与退化状态码表。

## 1. 模块契约与数据流

1. `parking_exp_registry`：维护不可变实验版本快照 `ExperimentEditionSnapshot(edition_id, version, config_hash, total_slots, baseline_variant, policy_payload, breaker_overlay)`，底层使用 SQLite WAL (`PRAGMA journal_mode=WAL`) + `registry_snapshot.json` 原子写入。
2. `lot_layer_router`：接收 `ParkingTrafficRequest`，按层分别检查熔断覆盖、`GarageOverrideRule` 优先级仲裁与半开区间时间窗 `[start_ts, end_ts)`，输出 `RouteArbitrationPlan`。
3. `driver_salt_bucketer`：接收各层 `WeightedVariantInput` 与 `salt`，通过 Hamilton 最大余额法构建连续整数槽表 `LayerSlotMap`，并以 SHA-256 计算确定性槽位 `slot_index ∈ [0, total_slots)`。
4. `parking_srm_checker`：接收 `BucketObservation`（支持显式权重或极端对数几率 `expected_logit`），输出 Pearson $\chi^2$、$G$ 统计量及生存函数 $p$ 值。
5. `queue_jam_breaker`：接收 `GateTelemetryEvent` 序列，计算单趟 Welford 排队时延统计与超时率，执行迟滞状态机（`CLOSED -> OPEN -> HALF_OPEN -> CLOSED`）并在状态切换时签发 `CacheInvalidationDirective`。
6. `occupancy_cuped_eval`：接收 `CupedObservationRecord` 面板，仅从实验前时间窗拟合 `theta` 与 `pre_mean_x`，输出 `CupedComparisonResult`。
7. `parking_ab_ledger`：以幂等键 `(request_id, layer_id, edition_id, config_hash)` 与 `event_key` 持久化裁决、熔断事件及统计审计记录，支持只读挂载场景自动回退到可写临时目录。

## 2. 核心数学公式与数值容限

### 2.1 正交加盐分桶与槽位守恒
- SHA-256 哈希映射：
  $$s = \text{int}_{64}(\text{SHA256}(\text{driver\_id} \mathbin{\Vert} \text{layer\_id} \mathbin{\Vert} \text{salt})[:8]) \bmod N_{\text{slots}}$$
- Hamilton 最大余额法（`Decimal` 算术）：
  $$q_i = \frac{w_i}{\sum_j w_j} N_{\text{slots}}, \quad b_i = \lfloor q_i \rfloor, \quad r_i = q_i - b_i$$
  剩余槽位 $R = N_{\text{slots}} - \sum_i b_i$ 按 $(-r_i, \text{variant\_id})$ 排序逐个分配 $+1$，确保 $\sum_i c_i = N_{\text{slots}}$。

### 2.2 LogSumExp 与卡方生存函数
- 稳定 LogSumExp（容忍 $\pm 500$ 对数几率输入）：
  $$m = \max_i x_i, \quad \text{LSE}(x) = m + \ln \sum_i e^{x_i - m}$$
- 卡方上尾生存函数 $p = Q(k/2, \chi^2/2)$ 通过级数展开（$x < a+1$）与修正 Lentz 连分式（$x \ge a+1$）在纯标准库下求解，相对 `Decimal` 参考值与 `df=2` 闭式解 `exp(-chi2/2)` 最大绝对误差 $< 10^{-9}$。

### 2.3 Welford 单趟二元归约与 CUPED 估计量
- 对任意偏移尺度数据 $x_i = 10^5 + \delta_i$，单趟维护：
  $$\bar{x}_n = \bar{x}_{n-1} + \frac{x_n - \bar{x}_{n-1}}{n}, \quad M_{2,x} \mathrel{+}= (x_n - \bar{x}_{n-1})(x_n - \bar{x}_n), \quad C_{xy} \mathrel{+}= (x_n - \bar{x}_{n-1})(y_n - \bar{y}_n)$$
  样本方差与协方差使用 $n-1$ 分母，相对 28 位 `Decimal` 双趟参考值最大绝对误差 $< 10^{-10}$。
- 严格防穿越 CUPED 参数（仅筛选 `period == "pre"` 且 `ts < experiment_start_ts`）：
  $$\theta = \frac{\widehat{\text{Cov}}_{\text{pre}}(Y, X)}{\widehat{\text{Var}}_{\text{pre}}(X)}, \quad Y^{\text{adj}}_i = Y_i - \theta (X_i - \bar{X}_{\text{pre}})$$
  标准误下限保护：$\text{SE} = \sqrt{\frac{\sigma^2_{\text{ctrl}}}{n_{\text{ctrl}}} + \frac{\sigma^2_{\text{trt}}}{n_{\text{trt}}} + \varepsilon}$，其中 $\varepsilon = 10^{-9}$。

## 3. 缓存失效键契约

`lot_layer_router`、`driver_salt_bucketer` 与 `occupancy_cuped_eval` 的内存缓存均以 `(edition_id, config_hash)` 作为一级失效前缀。任何策略权重调整或熔断状态切换都会改变 `config_hash` 并触发全链路缓存淘汰。

## 4. 退化状态码与错误码表

| 码值 | 所属模块 | 语义 |
|---|---|---|
| `CIRCUIT_BREAKER_BASELINE` | `lot_layer_router` | 车库处于熔断状态，强制回切基线变体 |
| `NO_ACTIVE_WINDOW_BASELINE` | `lot_layer_router` | 请求时间戳不在任何 `[start_ts, end_ts)` 窗口内，回退基线 |
| `OVERLAPPING_SCHEDULE_WINDOWS` | `lot_layer_router` | 同层存在重叠调度时间窗，拒绝静默覆盖 |
| `ZERO_TRAFFIC_OBSERVATIONS` | `parking_srm_checker` | 总观测数为 0，跳过卡方除零并返回 `p=1.0` |
| `SRM_ALERT_DETECTED` | `parking_srm_checker` | $p < \alpha$，判定流量比例显著失衡 |
| `EMPTY_CONTROL_OR_TREATMENT` | `occupancy_cuped_eval` | 实验组或对照组后周期无样本，安全返回零提升 |
| `ZERO_CONVERSION_BUCKET` | `occupancy_cuped_eval` | 桶内零转化事件，保持连续指标稳健统计且不崩 |
| `ZERO_VARIANCE_UNADJUSTED` | `occupancy_cuped_eval` | 前周期协变量方差 $\le \varepsilon$，强制 $\theta=0$ 退回未调整差值 |
| `LAYER_DEPENDENCY_CYCLE` | `parking_exp_registry` | 实验层 `depends_on` 存在环依赖，拒绝发布版本 |
| `STALE_EDITION_VERSION` | `parking_exp_registry` | 乐观锁版本号过期，拒绝陈旧提交覆盖 |
