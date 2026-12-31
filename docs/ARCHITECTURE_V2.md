# ZDH_V2 架构说明（v2.1）

> 本文件是 v2.1 架构的唯一权威描述。任何实现与本文冲突时，以本文为准；要改架构，先改本文。

## 0. 一句话定位

**纯核心 + 薄外壳**：核心只做「给定快照与种子，算出这一帧该按什么键」；抓屏、串口、文件、线程、时钟全部属于外壳，核心一行都不能碰。

```python
StepOutput = step(snapshot: WorldSnapshot, edge_book: EdgeBook, config: StepConfig, rng: RandomSource)
```

同一个快照序列 + 同一个 `rng_seed` ⇒ 1ms 级离线回放，输出 **100% 一致**。

## 1. 六条铁律

| # | 铁律 | 具体要求 | 违反后果（实测会发生什么） |
|---|------|----------|---------------------------|
| 1 | **纯核心** | `step()` 内禁止 `time.*` / `sleep` / `open` / `serial` / 线程 / 全局可变状态；时间只能读 `snapshot.captured_at` | 回放与实机分叉，问题无法复现，只能靠猜 |
| 2 | **可复现** | 核心所有随机必须来自 `core.random_source.RandomSource`；同种子同序列 | 拟人化动作每次不同，回归测试全部失效 |
| 3 | **唯一写入口** | 只有 `world_model` 能写世界状态；决策/技能只能读只读黑板 `WorldSnapshot` | 多个模块各写一份坐标，定位漂移互相打架 |
| 4 | **记忆物理隔离** | 运行期只输出带 `dirty` / `physics_signature` / `energy` / `external_interference` 标记的 `replay_v2`；长期库只能由离线 `consolidator` + 人工确认写入 | 脏数据（掉线、被打断）污染长期经验，越跑越蠢 |
| 5 | **安全壳优先** | 任何输出都必须包成 `ShellCommand`（幂等 `cmd_id` + Longest-Hold + 400ms 看门狗 + `release_all` 兜底） | 核心崩了键还按着，角色一路撞墙 |
| 6 | **单向依赖** | 只允许上层依赖下层；下层 import 上层即视为架构缺陷，评审直接打回 | 循环依赖 → 改一行炸一片，无法单测 |

## 2. 分层与单向依赖

```
            ┌─────────────────────────────────────────────┐
   最上层   │  runtime（装配 60Hz 闭环 + 黑匣子）           │  ui（Dashboard/Overlay）
            └───────────────┬─────────────────────────────┘
                            │ 只能向下
            ┌───────────────▼─────────────────────────────┐
   决策层   │  decision（值班经理 BT / 精力 / 拉黑 TTL）    │
            └───────────────┬─────────────────────────────┘
            ┌───────────────▼─────────────────────────────┐
   执行层   │  skills（原子技能 FSM）  humanize（拟人化）   │
            └───────────────┬─────────────────────────────┘
            ┌───────────────▼─────────────────────────────┐
   知识层   │  roadbook（EdgeBook）  memory（几何桶，只读）  │
            └───────────────┬─────────────────────────────┘
            ┌───────────────▼─────────────────────────────┐
   感知层   │  world_model（唯一写入口） perception capture  │
            └───────────────┬─────────────────────────────┘
            ┌───────────────▼─────────────────────────────┐
   地基     │  core（contracts/slots/failcodes/rng） config │
            └─────────────────────────────────────────────┘

   旁路（可依赖任意层，但绝不能被核心 import）：
     hardware_shell（硬件安全壳）、interrupts（打断）、consolidator（离线）、tools（开发期）、firmware（下位机）
```

硬性约束：

1. `core` 只 import 标准库；`config` 只 import 标准库。
2. `perception` / `capture` 不得 import `world_model`、`decision`、`skills`。
3. `decision` 只读 `EdgeBook` 契约，不得 import `skills` 内部实现（通过 `SkillRequest`/`SkillOutcome` 交互）。
4. `consolidator`、`tools`、`ui`、`runtime` 不得被任何下层 import。
5. 跨包通信一律走 `core/contracts.py` 里的冻结 dataclass，禁止传裸 dict / 裸 tuple。

## 3. 两阶段运行

### 3.1 阶段 A：进图 / 物理参数变化时执行一次（可离线）

```
静态地图像素 + 物理底座(resolved_physics) + 可选离线先验
        │
        ├─ 平台/梯子/传送点识别 → 图节点
        ├─ 图论寻路（A* / Dijkstra）→ 边集合
        ├─ 每条边烘焙：takeoff_window / landing_range / expected_airtime_sec
        │              timeout_sec / dynamic_sensitivity / can_drop_down / geom_key
        └─ 产出只读 EdgeBook（目录面 summary + 细则面 specs + safe_rest_spots + physics_signature）
```

触发重烘焙的三个条件（任一满足即作废当前 `EdgeBook`）：
- `map_id` 变化；
- `physics_signature` 变化（换移速/跳跃 %、重新标定物理表）；
- 核心报 `MAP_CHANGED` 失效码。

### 3.2 阶段 B：60Hz 单帧闭环

```
抓屏（DXGI→BitBlt→PrintWindow/mss，后台单槽容量 1）
   → perception 快线/慢线（各自 LatestSlot，读不到返回 None，绝不阻塞）
   → world_model（双阶段定位 + VR 夹边 + 决策前预测）→ WorldSnapshot（只读黑板）
   → decision（值班经理 BT 抢占 + 精力大周期状态机 + 临时拉黑 TTL）
   → skills（enter/tick/abort 原子技能 FSM，非阻塞 charge、三段 drop_down）
   → humanize（带种子、单调不提速、绝不改安全路径）
   → StepOutput.ideal_cmd
   → hardware_shell（回执回填预测 + Longest-Hold + 400ms 看门狗 + 幂等 cmd_id）
   → 黑匣子（60Hz 轨迹 + 低频 JPEG 缩略图）+ replay_v2
```

关键点：**单槽容量恒为 1**。积压的旧帧比丢帧更危险，它会让闭环用 300ms 前的画面做决定。

## 4. 契约清单（`core/contracts.py`，`SCHEMA_VERSION = 1`）

全部为 `@dataclass(frozen=True, slots=True)`；映射字段在 `__post_init__` 冻结为 `MappingProxyType`。

| 契约 | 归属层 | 说明 |
|------|--------|------|
| `FramePacket` | capture | 单帧采集结果（序号/时间/尺寸/黑屏/焦点/来源） |
| `MobEntity` | perception | 单只怪物（含 `conf` 与 `detected_at` 新鲜度）；`x`/`y` 可为 `None`＝该维度不可信，下游忘判空会直接 `TypeError` |
| `WorldState` | world_model | 当前位姿与定位质量（`loc_source` / `vr_clamped_*` / `probe_y_disagreement` / `teleport_expected`） |
| `MotionPrediction` | world_model | 决策前预测，决策层禁止自行外推 |
| `WorldSnapshot` | world_model | 唯一只读黑板（含 `energy` / `rest_state` / `physics_signature` / `platform_mob_density` / `prediction`）；`physics_signature=None` 表示**尚未接入物理底座**，禁止用空串冒充“已确定” |
| `EdgeSummary` | roadbook | 目录面：决策层批量扫描用 |
| `EdgeSpec` | roadbook | 细则面：执行层消费的完整边参数（含 `takeoff_window`、`landing_range`、`dynamic_sensitivity`、`can_drop_down`、`geom_key`） |
| `EdgePrecondition` | roadbook | 边的静态前置条件（`tag` + `details`） |
| `SafeRestSpot` | roadbook | 安全休息点（精力状态机允许停留） |
| `EdgeBook` | roadbook | 阶段 A 产物：`summary` + `specs` + `safe_rest_spots` + `physics_signature` |
| `SkillKeySpec` | skills | 技能按键/节流参数（`hold_mode` 三语义、`direction`、`range_min_max`、`cd_ms`） |
| `SkillParamLedger` | skills | 参数账单，`format_one_line()` 输出固定一行 |
| `SkillRequest` / `SkillOutcome` | decision ↔ skills | 请求/回报（含退出原因码、超时、外部打断、`resume_hint`） |
| `KeyPulse` / `ShellCommand` / `ShellFeedback` | hardware_shell | 幂等 `cmd_id`、优先级、`trigger_source`、`raw_pin_level`；`hold_exempt_keys ⊆ charge_keys ⊆ desired_holds` 且 `pulses` 与 `desired_holds` 不相交，均在构造期强校验 |
| `ReplayRecord` | memory | 带 `dirty`/`physics_signature`/`geom_key`/`energy`/`rest_state`/`external_interference`/`rng_seed` |
| `StepOutput` | core | `ideal_cmd` + `ledger` + `active_edge_id` + `state_tag` |

### 4.1 `SCHEMA_VERSION` 判据

当前 `SCHEMA_VERSION = 1`，其性质是**未落盘基线**：

| 情形 | 是否升版 | 说明 |
|------|----------|------|
| 首次落盘前就地修订字段（增加/删除/改类型/改默认值） | **不升版** | 尚无任何 `replay_v2` 文件依赖旧结构，升版号只会制造“假兼容” |
| 首次产生 `replay_v2` 落盘之后，任何字段增删或语义变更 | **必须升版** | 旧回放文件从此存在，版本号是唯一的兼容判据 |
| `ReplayRecord` 自身字段变更 | **必须升版**（无论是否已落盘） | 它是记忆/巩固的落地格式，改动即破坏离线汇总链路 |
| 仅新增 `__post_init__` 校验、不改字段 | 不升版 | 契约形状未变，属于收紧不变量；但若收紧会让历史数据非法，则等同字段变更，必须升版 |

升版同时必须：同步本表 → 更新 `tests/test_m0_smoke.py` 字段快照 → 通知视觉/硬件/UI 三位同事 → 在 `MIGRATION_PLAN.md` 记录旧版本的处置方式。

## 5. 三按键语义（tap / hold / charge）

同一个键通道只有三种语义，`ShellCommand` 与 `SkillKeySpec.hold_mode` 必须严格对齐：

| 语义 | 发出形式 | 释放方式 | 看门狗 |
|------|----------|----------|--------|
| `tap` 点按 | `pulses=[KeyPulse(key, hold_ms=...)]` | 由安全壳按时长自动释放 | 不参与 Longest-Hold |
| `hold` 按住 | `desired_holds=(key,)` | 下一次指令改写或 `release_all` | 超过 `max_hold_guard_ms` 强制抬键 |
| `charge` 蓄力 | `desired_holds` + `charge_keys` + `hold_exempt_keys=(key,)` | FSM 收到蓄力完成回执后主动释放 | **不豁免链路看门狗与单键硬上限，仅豁免普通键 Longest-Hold 误杀** |

### 5.1 指令优先级（写死，不得协商）

按优先级从高到低，**上游短路、下游无条件服从**：

1. **`release_all=True` 优先级最高（L2）**：任何场景下必须立即释放全部按键——包括 charge 蓄力中、
   Longest-Hold 未到期、多个 hold 并存、有脉冲排队。不得被任何豁免/守卫拦截，也不得“等下一次指令再释放”。
   构造期强制：`release_all=True` 时 `desired_holds` / `pulses` / `charge_keys` / `hold_exempt_keys` 必须全空，非空即 `ValueError`。
2. **强制抬键上限优先于 `charge` 豁免（L3）**：`max_hold_guard_ms` 是**硬上限**，按住的真实时长超过它必须强制抬键；
   `charge_keys` / `hold_exempt_keys` **不能突破**该上限，豁免只免除“普通键 Longest-Hold 误杀”，不免除上限。
3. **`priority` 数值只用于“同一帧内多条普通指令”的排序**，且**不能用于压过 L2/L3**：
   `priority` 与 `release_all` 走的是两条分支——`release_all` 是短路分支（不进优先级比较，直接全释放），
   `priority` 只在“都是普通指令”时生效；L3 的硬上限由安全壳计时器独立判定，与 `priority` 无关。

`max_hold_guard_ms` 语义裁定（回答 `docs/TEST_AND_EVAL_PLAN.md` §3.1 的待裁项）：

| 取值 | 语义 | 合法性 |
|------|------|--------|
| `0` | **未声明 guard**（等价“无守卫”），仅当本指令没有 `hold_exempt_keys` 时允许 | 合法 |
| `> 0` | 本指令的守卫窗口（硬上限） | 合法；charge 指令**必须**显式给非零值 |
| `< 0` | 非法 | 构造期 `ValueError` |

两条守卫不变式（`skills` 构造 charge 指令时必须满足，`hardware_shell` 负责执行与兜底）：

```
guard >= expect_hold_ms + charge_grace_ms      # 合法蓄力不许被误杀
guard <= FW_KEY_HARD_MAX_MS                    # 不得越过固件单键硬上限（3000ms）
```

帧换算约定（全仓唯一口径，见 `config/timing.py`）：秒 → `sec_to_frames()`，毫秒 → `ms_to_frames()`；
上表两个不变式在帧域比较时必须先换算成帧再比较，禁止各处自己写 `round(x * 60)`。

配套约束：
- **唯一出口**：任何模块发出的 `ShellCommand` **必须**经 `hardware_shell.dispatch.emit_command()`，禁止直接调
  `sender.send()`；该入口先跑 `validate_hold_guard()`，越界（`HoldGuardError`）时**不重试、不改值、不夹取**，
  丢弃原指令并改发 `release_all=True` 降级指令（`RELEASE_ALL_PRIORITY`），同时记 `FailCode.SKILL_TIMEOUT` 归因；
- **空指纹不得落盘**：`ReplayRecord.physics_signature` 必须是**非空**字符串（空串/纯空白构造即 `ValueError`）；
  物理未接线时 `WorldSnapshot.physics_signature is None`，`runtime.persistence` 只写黑匣子、跳过 `replay_v2`
  并记录 `skip_reason="unwired_physics"`——不许把"不知道物理参数"的样本混进记忆；
- **豁免必须与蓄力绑定（构造期强制）**：`ShellCommand` 要求 `hold_exempt_keys ⊆ charge_keys ⊆ desired_holds`；
  未声明 charge 就豁免、charge 键没被按住、豁免键不在 charge 集合内，三种越权组合一律 `ValueError` 拒绝构造；
- **`hold_exempt_keys` 非空 ⇒ `max_hold_guard_ms > 0`**：没有守卫窗口的“豁免”等于永久按住，构造期直接拒绝；
- **`pulses` 与 `desired_holds` 必须不相交（构造期强制）**：同一个键“既持续按住又定时脉冲”没有可判定语义，
  安全壳无法解释这一帧到底该按住还是该抬，因此构造即 `ValueError`；同一键的重复脉冲仍合法（连击）；
- `priority` 由 decision 给出，安全壳只认数值，不认来源（`trigger_source` 仅用于日志与回填）；
- 数值上限收口在 `config/timing.py`：`DEFAULT_MAX_HOLD_GUARD_MS=1200`、`CHARGE_GUARD_CEIL_MS=3000`、
  `FW_KEY_HARD_MAX_MS=3000`（固件硬上限镜像，不可下调、不可关闭）。`core` 层只做结构性校验（不 import `config`），
  数值上限由边界层 `hardware_shell/guard.py::validate_hold_guard()`（`0 < guard <= CHARGE_GUARD_CEIL_MS`，
  越界抛 `HoldGuardError`，不静默夹取）与 `plan_hold_guard()`（按 `expect_hold_ms + charge_grace_ms` 规划，
  超上限要求拆段而非降上限）执行。

## 6. `drop_down` 三段下跳时序

顺序敏感，禁止调换；常量全部来自 `config/timing.py`。

```
t=0.00s  ── ① 按下「下」键            DROP_PRESS_SEC      = 0.10s  (6 帧)
t=0.10s  ── ② 「下」保持中，点按「跳」  DROP_JUMP_MS        = 60ms   (4 帧)
t=0.16s  ── ③ 跳起后继续按住「下」      DROP_POST_JUMP_SEC  = 0.08s  (5 帧)   ← 保证穿越平台而非原地小跳
t=0.24s  ── 动作段结束  DROP_TOTAL_SEC = 0.24s → DROP_TOTAL_FRAMES = 14 帧（派生，非手写）
t≤0.49s  ── ④ 空中锁定，禁止任何跳跃类指令  DROP_AIR_LOCK_SEC = 0.25s (15 帧)
```

总帧 `DROP_TOTAL_FRAMES` **必须由 `sec_to_frames(DROP_TOTAL_SEC)` 派生**：手写 6+4+5=15 帧会与 0.24s 自相矛盾。
分段帧各自四舍五入后相加（6+4+5=15）与总帧（14）允许相差 1 帧，这是唯一允许的取整差。
`config/timing.py` 导入时执行 `_assert_timing_invariants()` 自检（秒值之和、帧-秒半帧误差、空中锁定覆盖整段），
常量被人改错时**启动即崩**，不允许带病跑 60Hz 闭环。

FSM 要求：
- `enter` 记录 `drop_started_at`，`tick` 只按 `snapshot.captured_at` 推进，**不得用真实 sleep**；
- 空中锁定期间若收到跳跃请求，直接返回 `SkillExitReason.PRECONDITION_FAILED`，不排队；
- 超时判定用 `DROP_TOTAL_SEC` 作为下限，`EdgeSpec.timeout_sec` 作为上限；
- 落点校验读 `EdgeSpec.landing_range`，失败报 `FailCode.BOUNDS_REJECTED`，不重试同一时序。

## 7. 几何桶规则（`memory/geom_bucket.py`）

编码（发布后不得更改，历史桶全靠它对齐）：

```
climb_up     →  climb_up|dx=<16px 桶>|edge=<safe|mid|tight|off_near|off_far|unk>|h=<64px 桶>
jump_up      →  jump_up|dx=<16px 桶>|dy=<64px 桶>
jump_across  →  jump_across|gap=<16px 桶>|dy=<64px 桶>
桶主键        →  {physics_signature}|{geom_key}
```

规则：
1. **粒度**：水平量（`dx` / `gap`）16px 网格，垂直量（`dy` / `h`）64px 网格；
2. **取整**：`floor` 对齐桶下界（不用四舍五入，避免负数边界来回漂移）；
3. **edge 分级**（由 `TRIGGER_X_OFFSET_LIMIT=48`、`RELEASE_LEAD_LIMIT=32` 派生）：
   `safe ≤16px` → `mid ≤32px` → `tight ≤48px` → `off_near ≤96px` → `off_far >96px`，未知记 `unk`；
4. **样本门槛**：`BUCKET_MIN_SAMPLES=3`，不足 3 次的桶只记录、不下发参数；
5. **在线更新**：`BUCKET_EMA_ALPHA=0.3`（仅 consolidator 使用，运行期零写盘）；
6. **成功率**：`beta_smooth_rate()` = Beta(1,1) 平滑，`total=0` 返回 `0.5`，防止 1/1 被当成 100%；
7. **禁止预置**：不允许在代码里塞任何“历史经验数值”，初值一律来自物理底座或空桶。

## 8. 记忆物理隔离

- 运行期产出只有 `replay_v2`（含 `dirty` / `dirty_reasons` / `physics_signature` / `geom_key` / `energy` / `rest_state` / `external_interference` / `rng_seed`）；
- 脏标记来源：`SERIAL_DISCONNECT`、`USER_YIELDED`、`LIE_DETECT`、`SENSOR_LOST`、`MAP_CHANGED`、掉帧超阈；
- `consolidator` 只在离线运行：按 `{physics_signature}|{geom_key}` 跨图汇总 → 出候选 → **人工确认** → 入库；
- 物理指纹变化即视为换桶，旧桶数据保留但不再参与新指纹下的决策。

## 9. 控制与外置接口

| 接口 | 规则 |
|------|------|
| Dashboard Controller 桥 | 异步；**唯一**持有 2.5s 心跳租约（`DASHBOARD_LEASE_GRACE_SEC`）；参数热更新只允许在“站稳边界”原子提交 |
| Overlay | 纯旁路，只读，零开销；不得阻塞闭环线程 |
| 测谎外置接口 | 无外接 / 断连 / 超时 ⇒ 立即暂停并报警（`LIE_DETECT`） |
| 失焦 / 真人操作 | 默认让权暂停（`INPUT_UNFOCUSED` / `USER_YIELDED`），恢复需显式确认 |
| 硬件安全壳 | 400ms 看门狗（`WATCHDOG_TIMEOUT_SEC`）、幂等 `cmd_id`、`release_all` 兜底、回执回填预测 |

## 10. 失效码（`core/failcodes.py`）

`STUCK`、`INPUT_UNFOCUSED`、`USER_YIELDED`、`DOUBLE_ZERO_MOTION`、`BOUNDS_REJECTED`、`PROBE_DISAGREE`、`SENSOR_LOST`、`LIE_DETECT`、`HP_EMPTY_ALERT`、`MAP_CHANGED`、`SKILL_TIMEOUT`、`SERIAL_DISCONNECT`、`UNKNOWN`。

会话级告警必须用枚举，禁止自造字符串；`FailCodeAggregator` 做分钟级聚合（时间由调用方传入，保证回放一致）。

## 11. 物理底座与指纹

- 唯一真相源：`config/physics_profile.json`（`schema_version=1`）；
- 已实测 7 项：`max_speed=125.0`、`push_accel=1400.0`、`drag_accel=800.0`、`jump_speed=555.0`、`gravity=2000.0`、`climb_speed=110.0`、`obs_lag=0.03333333333333333`；
- 未标定项（`teleport_dist` 等）必须 `value=null` + `source="uncalibrated"`，**禁止填猜测值**（加载器会直接报错）；
- 缩放规则（`config/physics_resolver.py`）：`speed_pct` 缩放 `max_speed`、`climb_speed`；`jump_pct` 缩放 `jump_speed`；`gravity`/`drag_accel`/`push_accel` 不随 UI 变化；
- 百分比合法区间 `[10, 300]`，非法/缺失/非数值一律回退 `100` 且 `source="fallback_default"`（Dashboard 必须显式提示，不许静默）；
- `compute_physics_signature()`：键排序 + 定点格式 + blake2s，输出 10 位十六进制短指纹，跨进程稳定。

## 12. 里程碑

| 阶段 | 目标 | 交付判据 |
|------|------|----------|
| **M0**（本次） | 地基与契约 | 目录骨架 + `core/contracts.py` + slots/failcodes/rng + timing/physics + geom_bucket + 文档；`python -m pytest -q` 绿 |
| **M1** | 感知闭环 | capture 单槽 + perception 快慢线 + world_model 定位/VR 夹边；可产出可回放的 `FramePacket`/`WorldSnapshot` 序列 |
| **M2** | 路书与执行 | 阶段 A 烘出 `EdgeBook`；skills FSM + decision BT 在单图跑通「走到目标点」 |
| **M3** | 安全与拟人化 | 安全壳看门狗/Longest-Hold 实测生效；humanize 单调不提速；interrupts 测谎与让权；黑匣子可回放 |
| **M4** | 记忆与巩固 | `replay_v2` 落盘规范 + consolidator 几何桶汇总 + 人工确认入库流水线 |
| **M5** | 产品化 | Dashboard 租约与原子热更新、Overlay、开箱即用安装与标定向导 |

## 13. 已知待办与风险

1. 缩放规则（`speed_pct → climb_speed`）为工程假设，需在 M3 用实测数据校验；
2. `teleport_dist` 未标定，`teleport` 边在 M2 只允许走“显式保守值”或直接禁用；
3. 单槽抓屏在极端掉帧下的表现需在 M1 用压测确认（参考 `BLACKBOX_TRACE_WINDOW_SEC`）。

## 14. 契约演进待议（M1 前裁定，`SCHEMA_VERSION` 升级时统一处理）

感知侧设计稿（`docs/PERCEPTION_DESIGN.md` §8）对 `FramePacket` / `MobEntity` 提出了更丰富的字段（毫秒单调时间戳、`buffer_id`/`version` 撕裂检测、`pix_fmt`、`bbox`、`reasons` 等）。当前裁定：

| 议题 | 裁定 | 理由 |
|------|------|------|
| `mobs_age_ms` 默认值 | **已采纳**：改为 `float \| None = None` | `0.0` 会被误读为“刚刚检测到”，默认值不许撒谎 |
| 时间戳单位 | **保持 float 单调秒**，不改成 ms 整数 | 换单位是破坏性变更，需与黑匣子/回放一起改；本仓库统一 `*_at` 秒、`*_ms` 毫秒 |
| `FramePacket` 富字段（撕裂检测/像素格式/ROI） | **暂不并入 schema 1**，M1 定稿后再升 `SCHEMA_VERSION = 2` | 采集侧尚未实现，先冻结最小契约，避免空字段成为事实负担 |
| 空集与未知的区分（T4 / T6 裁定） | **已裁定，不加字段**：`mobs=()` 且 `mobs_age_ms is None` ⇒ **未知**（本轮没看到/感知未产出）；`mobs=()` 且 `mobs_age_ms is not None` ⇒ **已知本帧无怪**（真的清图了） | 组合语义已经能无歧义表达三种状态（未知 / 空场景 / 有怪），再加 `mobs_known` 之类的布尔字段只会产生第二真相源与“两个字段互相矛盾”的新故障模式；决策层必须按 `mobs_age_ms` 判空，禁止只看 `mobs` 长度 |
| `MobEntity` 的 `world_x/world_y` | **不进 schema 1** | 世界坐标只能由 `world_model` 唯一写入，感知层填坐标会破坏铁律三 |
| bbox → anchor 换算归属（M1.5 裁定） | **归 `world_model`**：`perception` 只出屏幕系 `bbox + cls + conf + 时戳`；`MobEntity.x/y`（世界系）由 `world_model` 用自身定位结果换算，`anchor` 取**脚底中心**；`core` 不参与换算，`perception` 不计算世界坐标 | 世界坐标只能有一个写入口（铁律三）。感知若同时给世界坐标，就会与 `world_model` 的位姿形成第二真相源，离线回放立刻分叉 |
| `ReplayRecord.physics_signature` 空值（M1.5 裁定） | **保持必填 `str`**，`__post_init__` 拒绝空串/纯空白（不改成 `str | None`，避免字段变更触发升版）；物理未接线时在 `runtime.persistence` 入口跳过 `replay_v2` 落盘并记 `skip_reason="unwired_physics"` | 空指纹样本既不能归桶也不能复现，落盘即污染长期库；在入口拒绝比在契约里“允许空值”便宜且不留后门 |
| `MobEntity.x/y` 可空（T5 拍板） | **已采纳**：改为 `float \| None`，`None`＝该维度不可信 | 半个坐标算出的落点比“没有坐标”更危险；下游忘判空会在算术处立刻 `TypeError`，不允许静默降级 |

## 15. M2 落地说明（路书 / 技能 / 决策 / 拟人化）

| 模块 | 文件 | 关键约定 |
|------|------|----------|
| 静态地图 | `roadbook/static_map.py` | 由 `drafts/` 迁入（消费方是 roadbook，格式必须跟着消费方走）；纯数据 + 显式读写 |
| 运动学 | `roadbook/kinematics.py` | 窗口/滞空的唯一公式来源；`airtime_for_dy()` 取**下落分支根**，够不着返回 `None`（禁止夹取） |
| 烘焙 | `roadbook/baker.py` | `walk` 用“交界点 ± 8px 过渡窗”；`jump_up` 需高差 ≤ 最大跳高（555²/4000 ≈ 77px）；`jump_across` 需 `reach ≥ gap + 8px`；`drop_down` 超时下限为 `DROP_TOTAL_SEC`；`teleport` 仅在 `teleport_dist` 已标定时生成 |
| 选边 | `roadbook/router.py` | 目录面上的 Dijkstra；代价 `timeout_sec × (1 + 敏感度)`；同代价按 `edge_id` 稳定出堆（可复现） |
| 技能 | `skills/{base,motion,attack,engine}.py` | 技能只产 `SkillIntent`，**不造 `ShellCommand`**；时间全部取 `captured_at`；`drop_down` 时序起点＝**进入起跳窗口那一帧**（不是受理帧），空中锁定在**受理侧**拒绝而不排队 |
| 决策 | `decision/{energy,blacklist,tree,manager}.py` | 优先级链：生存抢占 → 精力 → 战斗 → 转场 → 待命；**唯一出口** `emit_command()`；通过 `SkillEnginePort` / `IntentView` 结构协议与技能交互（不 import `skills` 实现） |
| 拟人化 | `humanize/modifier.py` | 只抖 `pulses`：`delay_ms` 只增、`hold_ms` 只减（单调不提速，保持时长有硬下限）；安全路径原样透传且**不消耗随机数** |

新增时间常量（`config/timing.py`，导入即自检）：`KEY_TAP_MS=40`、`COMBO_STEP_GAP_MS=140`。

### 15.1 结论：真实路径不存在「guard 越界意图」的构造点

**真实技能/决策路径不可能产出 `max_hold_guard_ms` 越界的 `ShellCommand`**，四级约束按顺序兜住：

1. **唯一数值出口在 `skills/attack.py`**：全仓只有 `hold` / `charge` 两种语义会申请非零 guard，
   且一律经 `hardware_shell.guard.plan_hold_guard()` 计算——需求超过 `CHARGE_GUARD_CEIL_MS` 时该函数
   **抛 `HoldGuardError` 而不是夹取**，技能随即结束为 `PRECONDITION_FAILED`（`resume_hint` 明确要求拆段）；
   返回值的上界恒为 `≤ CHARGE_GUARD_CEIL_MS`（且 `≤ FW_KEY_HARD_MAX_MS`）。
2. **`motion.py` 的四类动作技能从不填 guard、从不声明豁免**（`max_hold_guard_ms=0`、`hold_exempt_keys=()`），
   `walk/jump/climb/drop` 物理上不产生蓄力语义。
3. **`SkillIntent` 构造期强制结构不变量**：`hold_exempt_keys ⊆ charge_keys ⊆ desired_holds`、
   豁免非空 ⇒ `guard > 0`、`guard ≥ 0`；因此“无守卫的豁免”在技能侧就构造不出来。
   （注意：`SkillIntent` **刻意不校验数值上界**——上界属于 `config.timing` 的数值口径，
   在 `core/skills` 里再存一份就成了第二真相源，一旦两处漂移反而会漏判。）
4. **`decision/manager.py` 只做字段搬运**：把 `intent.max_hold_guard_ms` 原样写进 `ShellCommand`，
   没有任何加法/乘法/默认值补全，因此不会“算出”越界值。

最后 `hardware_shell.dispatch.emit_command()` 的 `validate_hold_guard()` 仍是**唯一的硬闸**：
`0 < guard ≤ CHARGE_GUARD_CEIL_MS` 不满足即丢弃原指令、改发 `release_all`。假引擎用例
（`tests/test_m2_decision.py::test_guard_overflow_is_degraded_not_retried`）覆盖的是**这道闸本身的
失效路径**，而不是“真实技能会越界”——即：闸必须能兜住任何未来新增的、绕过第 1～3 条约束的构造点。
若将来新增技能直接手写 guard，本结论失效，必须同时更新本节与该用例。

M2 明确未做的部分（写在这里防止误解）：
1. `teleport` 没有原子技能实现（`teleport_dist` 未标定，`make_motion_skill()` 显式拒绝）；
2. `StepOutput.ledger` 仍为 `None`（参数账单要等 M4 的 prior/residual 数据，当前不虚构数值）；
3. `drop_down` / `walk` / `teleport` 的 `geom_key` 使用本地编码（`drop_down|dy=…`、`walk|w=…`），
   `memory/geom_bucket.py` 只登记了三类动作键，统一口径列为 M3 债务。
