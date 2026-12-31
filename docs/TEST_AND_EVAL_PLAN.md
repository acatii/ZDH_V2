# ZDH_V2 测试与验收计划（M1~M5 可量化口径）

> 维护者：测试与数据分析（测试/机制/数据）
> 基线：`main` @ `7c66428`（M1 第一批合入；M0 骨架起点 `9edffc9`，M0.1 复审 `4adaa20`）
> 定位：**本文是唯一的验收口径。** 任何“跑通了”“感觉快了”都不算通过，只有本文指标达到阈值并留下证据才算通过。
> 权限边界：测试侧只写 `tests/` 与本文；发现核心业务代码缺陷**一律退回核心架构修复**，测试侧只保留现场（replay 片段 + 日志 + 复现步骤），不改业务代码。

---

## 0. 结论速览（当前状态）

| 里程碑 | 状态 | 阻断项 |
|--------|------|--------|
| M0 地基与契约 | ✅ 通过（M0 + M0.1 复审） | 无（`python -m pytest -q` 当前 → 715 passed，含 `tests/` 618 + `ui/tests` 97） |
| M1 感知闭环 | 🟡 部分通过 | L1 离线 6 项（M1-3/6/7/9/10/11）已达成；M1-1/2/4/5/8 需实机采集（见 §3.2） |
| M2 路书与执行 | 🟡 离线部分通过 | L1 离线全绿（烘焙/时序/抢占/拉黑/唯一出口/双跑一致，见 §1.8）；实机指标 M2-1/3/5/6/7/8/9 待补；`teleport_dist` 等 6 项未标定 ⇒ 传送边持续禁用 |
| M3 安全与拟人化 | ⬜ 未开始 | 物理缩放规则（`speed_pct → climb_speed`）为工程假设，需本阶段实测裁决 |
| M4 记忆与巩固 | ⬜ 未开始 | `replay_v2` 落盘格式未定稿 |
| M5 产品化 + 离线巩固器 A/B | ⬜ 未开始 | A/B 口径已定稿（见 §7.2） |

---

## 1. 总则

### 1.1 三层测试，缺一不算通过

| 层 | 名称 | 运行方式 | 判定 | 谁来跑 |
|----|------|----------|------|--------|
| L1 | 单元/契约 | `python -m pytest -q` | 全绿、零 skip、零 xfail | 每次提交 + CI |
| L2 | 回放回归（replay_v2） | 固定快照序列 + 固定 `rng_seed` 离线重跑 | 逐帧 `StepOutput` diff = 0 | 每次涉及 core/skills/decision 的提交 |
| L3 | 实机/硬件 | 真机 + 黑匣子采集 | 本文各阶段量化指标达标 | 阶段验收时，至少 3 轮独立 session |

### 1.2 铁律（测试侧自我约束）

1. **数据说话**：任何结论必须附样本量 `n` 与前提条件；`n` 不足时结论只允许写“数据不足”。
2. **可复现优先**：不能离线复现的问题，先补 replay 采集能力，再谈修复；禁止“重启一下就好了”结案。
3. **不猜参数**：缺少标定值的项（如 `teleport_dist`）在测试里只能用“功能被禁用/回退”的断言，绝不写猜测阈值。
4. **只测不改**：测试侧不修业务代码；缺陷退回核心架构，并附最小复现。

### 1.3 基线结果（M0 → M2 离线验证轮，实跑记录）

当前基线（M2 离线验证轮；`test_m2_*` 由执行/硬件/拟人化各角色落地，测试侧本轮补缺口）：

```
$ python -m pytest -q
715 passed in 14.69s
$ python -m pytest -q --collect-only
715 tests collected in 1.71s
```

- 用例分布（`tests/` 618 + `ui/tests` 97 = **715**）：`test_m0_contracts` 48、`test_m0_smoke` 146、`test_m1_capture_*`（core 14 / frame 12 / live_win32 8 / safety 12 / service 7 / target_gone 14）、`test_m1_emit_command` 4、`test_m1_hold_guard_ceiling` 6、`test_m1_perception` 40、`test_m1_persistence` 12、`test_m1_shell_invariants` 15、`test_perception_*` 94、`test_layer_boundaries` **18**、`test_repo_hygiene` 2、**M2 系列 `test_m2_capture_calibration` 13 / `test_m2_decision` 25 / `test_m2_hardware_ascii` 22 / `test_m2_hardware_dispatch` 10 / `test_m2_humanize` 8 / `test_m2_roadbook` 31 / `test_m2_skills` 28**。
- 合计 **715 passed，零 skip、零 xfail**；感知/采集子集无回归（真实素材标定 `test_perception_realcalib` 11 项、进程消失检测 `test_m1_capture_target_gone` 14 项）。
- 历史沿革：M0 首验 173（`9edffc9`）→ M0.1 194（`6d270a6`/`4adaa20`）→ M1 第一批 326（`7c66428`）→ 测试第二批 363 → 454（补 `ui/tests`）→ 457（B1 + 接线复核）→ 517（M1.5）→ **715**（M2 离线轮；含各角色并行新增，本轮测试侧新增 25 项：`test_m2_hardware_dispatch` +3、`test_m2_roadbook` +5、`test_m2_skills` +3、`test_m2_decision` +3、`test_layer_boundaries` +11）。
- ✅ 门禁缺口仍为关闭状态：`pyproject.toml` 为 `testpaths = ["tests", "ui/tests"]`，UI 97 项已纳入全量。
- 耗时随机器与字节码缓存波动，**通过判据只看 passed 数与 0 skip/0 xfail，不看秒数**。
- 运行环境：Windows / Python 3.11+ / pytest ≥ 7，`pyproject.toml` 已设 `pythonpath=["."]`。
- 零 IO 声明：仅 `test_m0_smoke.py` 读取 `config/physics_profile.json`、`tests/m2_support.py` 读同一真相源；`test_perception_realcalib` 读真实标定素材；其余全部内存对象、不建窗口、不开 GPU、不读真实时钟。

**时间敏感用例加固（UI 侧反馈的抖动）**：`test_latest_applies_precise_action_age_gate` 原写法用真实时钟 + `sleep(0.05)`，全量并行时采集线程可能在这 50ms 内插进一帧新帧（帧年龄≈0）导致偶发失败。现改为注入可控时钟 `_StepClock`（冻结 + 显式 `advance`），并**先停线程再推进时钟**，年龄完全由测试决定：`age == limit` 不算过期、`age > limit` 必过期。单跑 8 次 + 全量 3 次全绿，未改任何业务逻辑。

M0 冒烟/契约覆盖矩阵（194 用例；未标注文件的均在 `tests/test_m0_smoke.py`）：

| 验收要求 | 覆盖用例（`tests/test_m0_smoke.py`） | 关键断言 |
|----------|--------------------------------------|----------|
| 全部契约不可变 | `test_contract_every_field_rejects_assignment`（参数化 19 份契约 / `__all__` 27 个公开名） | 逐字段 `setattr` 必抛 `FrozenInstanceError`；未知属性亦拒绝 |
| 契约字段完整性 | `test_contract_field_snapshot`、`test_contract_registry_matches_expectation` | 字段名+顺序快照；`__all__` 常量表与测试登记表双向一致（漏登记=漏测试） |
| `SkillKeySpec` 三语义 | `test_hold_mode_has_exactly_three_semantics`、`test_skill_key_spec_accepts_each_hold_mode` | `HoldMode` 恰为 `tap/hold/charge`；`hold_ms_range` 上界 ≥ 下界 |
| `ShellCommand` 豁免字段 | `test_shell_command_default_has_no_hold_exemption`、`test_shell_command_charge_exemption_is_explicit` | 默认 `hold_exempt_keys=()`；`hold_exempt_keys ⊆ charge_keys ⊆ desired_holds`（构造期强校验）；`release_all` 可独立成立 |
| `format_one_line()` 固定一行 | `test_ledger_one_line_exact_format`、`..._is_single_line_and_repeatable`、`..._ignores_mapping_order`、`..._empty_fields_render_dash` | 逐字符锁定整行；无 `\n`；键排序无关；空表输出 `-` |
| `ReplayRecord` 脏标记 + 指纹 | `test_replay_record_dirty_has_no_default`、`..._fingerprint_fields_present`、`..._dirty_reasons_are_auditable` | `dirty` 无默认值（缺参即 `TypeError`）；`{physics_signature}\|{geom_key}` 可无损拆回 |
| `LatestSlot` 覆盖/过期/失效 | `test_latest_slot_overwrite_returns_previous_and_bumps_version`、`..._read_does_not_clear`、`..._invalidate_makes_value_stale`、`..._never_queues_old_frames` | 覆盖返回旧值；`version` 单调；`invalidate()` 后读到 `None` 且 `version` 前进；写 100 次只留最后 1 个 |
| `FailCode` 未知码兜底 + 分钟聚合 | `test_failcode_has_unknown_fallback_member`、`test_aggregator_rejects_unknown_code_type`、`..._minute_boundary_and_window`、`..._accumulates_multiple_codes_and_counts`、`..._is_replay_deterministic` | `UNKNOWN` 存在；自造字符串必 `ValueError`/`TypeError`（不静默吞）；60.0s 跨分钟、窗口裁剪、负 count 拒绝、同序列同结果 |
| 真相源恰 7 项实测 | `test_profile_json_declares_exactly_seven_measured_fields`、`..._uncalibrated_fields_have_no_guessed_value`、`..._loader_agrees_with_json`、`..._rejects_guessed_value` | 实测集合恰为 7 项且数值逐一锁定；未标定 6 项 `value=null`；反例文件必须报错 |
| 物理解析器合法换算/非法兜底/指纹敏感 | `test_legal_percent_scales_only_documented_keys`、`test_illegal_percent_falls_back_with_explicit_evidence`（12 组非法输入）、`test_signature_differs_for_different_speed_and_jump`、`..._only_depends_on_values_and_percent` | 仅 `max_speed/climb_speed` 随 `speed_pct`、`jump_speed` 随 `jump_pct`；`gravity/drag/push/obs_lag` 不变；非法输入回退 100% 且带 `fallback_default` 证据与项名；4 组组合指纹互不相同 |
| 几何桶三类键/绳底 5 档/指纹隔离/平滑 | `test_three_action_bucket_key_formats`、`test_climb_edge_five_tiers`（12 组边界）、`test_climb_edge_tiers_cover_all_labels`、`test_bucket_isolation_by_physics_signature`、`test_beta_smooth_rate_math`（8 组） | `climb_up/jump_up/jump_across` 键格式；`safe≤16 < mid≤32 < tight≤48 < off_near≤96 < off_far` + `unk`=6 档全覆盖；不同指纹必得不同桶键；`(s+1)/(t+2)` 且永不等于 1.0 |
| M0.1 新增契约不变量（核心架构补测，`tests/test_m0_contracts.py`） | `test_edge_spec_normalizes_ranges_to_tuples`、`test_edge_spec_rejects_inverted_or_malformed_range`、`test_edge_precondition_details_are_deep_copied`、`test_skill_key_spec_hold_range_is_normalized_and_validated`、`test_skill_key_spec_range_min_max_normalized_and_validated`、`test_skill_request_target_mob_ids_normalized_to_tuple`、`test_skill_request_rejects_illegal_target_mob_ids`、`test_mob_entity_xy_may_be_none_and_fails_loudly_downstream`、`test_shell_command_rejects_exemption_without_charge_semantics`、`test_shell_command_rejects_charge_key_that_is_not_held`、`test_shell_command_rejects_exempt_key_outside_charge_keys`、`test_shell_command_accepts_bound_charge_exemption`、`test_shell_command_rejects_pulse_overlapping_held_key`、`test_shell_command_allows_pulse_on_key_not_held`、`test_drop_total_frames_is_derived_from_seconds`、`test_timing_module_self_check_passes_on_import` | 区间字段归一化为 `(下限,上限)` 且 `下限 ≤ 上限`；`target_mob_ids` 拒绝非整数/bool/负数/重复；`MobEntity.x/y` 可为 `None` 且下游算术直接 `TypeError`（不静默算错）；`hold_exempt_keys ⊆ charge_keys ⊆ desired_holds` 三种越权组合一律 `ValueError`；`pulses` 键与 `desired_holds` 重叠必拒绝、同键重复脉冲仍合法；`DROP_TOTAL_FRAMES` 由秒派生（14 帧）且导入期不变式自检通过 |

> 字段快照门禁的升版判据以 `docs/ARCHITECTURE_V2.md §4.1` 为准：首次产生 `replay_v2` 落盘前可就地修订字段而不升版；`ReplayRecord` 字段变更无论是否落盘**必须**升版。改字段却没同步 `EXPECTED_FIELDS`，`pytest` 必红——这是该判据的执行闸。

### 1.4 M0 遗留问题台账（M1 第一批 @ `7c66428` 复核后）

| # | 状态 | 问题（复核后表述） | 证据 | 影响面 | 建议 / 处置 |
|---|------|--------------------|------|--------|-------------|
| M0-1 | ✅ 已关闭（取消契约，2026-12-31 拍板） | 原问题：任务书提到 `TaskItem` 契约，但 `core/contracts.py` 与 `ARCHITECTURE_V2 §4` 均无此项。**拍板结论**：正式取消 `TaskItem`，**不新增**进 `core/contracts.py`；跨模块交互统一走 `EdgeBook` + `SkillRequest`/`SkillOutcome` + `StepOutput`；M2 `decision/` 若需多步队列，先用**模块内私有结构**（不出包、不被其他模块 import） | 拍板前核对：`__all__` 27 个公开名 / 19 份 dataclass 契约，全仓 `grep TaskItem` 无命中 | 无（原“契约缺失”疑虑消除，反而少一层共享可变状态） | 关闭。守门：M2 若真出现跨模块共享队列需求，必须重新立项评审（按 `ARCHITECTURE_V2 §4.1` 判据决定是否升版），不得用私有结构夹带跨模块状态 |
| M0-2 | ✅ 已关闭（函数 `7c66428` + 接线 `ea01020`） | `coerce_failcode(raw)`：枚举原样返回；字符串先精确、再 `upper()` 容忍大小写与首尾空白；其它类型落 `UNKNOWN`，绝不抛错。**接线已复核通过**：唯一调用点为 `runtime/adapters.failcodes_from_snapshot()`（遍历 `degraded.reasons` / `anomalies.names()` / `reasons`），由 `runtime/runner.py` 每帧调用；无法归类的诊断名**不**转 `UNKNOWN` 报警（避免噪声淹聚合器） | 函数：`test_m0_2_coerce_failcode_never_raises`（13 组）、`..._coerced_unknown_flows_into_aggregator`；接线：`test_m0_2_wiring_converts_diagnostic_names_in_first_seen_order`、`..._drops_unknown_noise_instead_of_alarming`、`..._survives_broken_or_missing_snapshot` | 原“外部字符串打断 60Hz 闭环”风险消除 | 关闭。守门：`FailCodeAggregator.record()` 仍只收枚举；新增边界来源必须走 `failcodes_from_snapshot`（或其同构包装），不得绕过 |
| M0-3 | 🔵 开放（建议维持） | `LatestSlot` 仍无时间戳/TTL，“过期”只能靠 `invalidate()` + `version` 判断 | `test_latest_slot_read_does_not_clear`、`..._invalidate_makes_value_stale`；`core/slots.py` 自 `9edffc9` 未变 | 感知侧若需“帧年龄”判断，必须读 `FramePacket.captured_at`，槽本身不给答案 | 维持现状（槽只管搬运，年龄由字段算）；若 M1 出现“消费端忘了看新鲜度”类缺陷，再评估加 `put(value, at)` |
| M0-4 | 🔵 开放（待实机） | 物理缩放规则仍是工程假设：`speed_pct → max_speed/climb_speed`、`jump_pct → jump_speed`，`gravity/drag_accel/push_accel` 不随 UI 变化（`config/physics_resolver.py` 自 `9edffc9` 未变） | `test_legal_percent_scales_only_documented_keys` 只锁定“当前实现如此”，不能证明“游戏真的如此” | 假设错误 ⇒ 所有路书 `takeoff_window`/`landing_range` 与桶内参数整体失真 | M3 用实机实测裁决（方法见 §5.1）；校验不通过则改缩放规则并同步本文与测试 |
| M0-5 | ✅ 已关闭（`7c66428`） | 原问题：脏标记与原因不一致也能构造成功。修复：`ReplayRecord.__post_init__` 双向校验——`dirty=True` 却无原因 ⇒ `ValueError("dirty=True 时 dirty_reasons 不得为空")`；`dirty=False` 却带原因 ⇒ `ValueError("必须为空")` | 回归用例：`tests/test_m1_perception.py::test_m0_5_dirty_flag_and_reasons_must_agree`、`..._dirty_reasons_are_frozen` | M4/M5 的样本审计链路（“这条回放能不能进长期库”）有了硬保证 | 关闭。按 `ARCHITECTURE_V2 §4.1`「仅加校验不改字段 ⇒ 不升版」处理 |
| M0-6 | ✅ 已关闭 | 原问题：`ShellCommand` 未强制 `hold_exempt_keys ⊆ desired_holds`，也未与 `charge` 语义绑定 | 修复：`6d270a6` 新增 `charge_keys` 并强制 `hold_exempt_keys ⊆ charge_keys ⊆ desired_holds`；`4adaa20` 追加 `pulses` 与 `desired_holds` 互斥。回归用例：`test_shell_command_rejects_exemption_without_charge_semantics` / `_rejects_charge_key_that_is_not_held` / `_rejects_exempt_key_outside_charge_keys` / `_accepts_bound_charge_exemption` / `_rejects_pulse_overlapping_held_key` / `_allows_pulse_on_key_not_held` | 原安全风险（免绕过 400ms 看门狗）已消除 | 关闭。遗留口径：M3 需审计“唯一构造点”，运行期出现任何 `try/except ValueError` 吞掉拒绝即视为新缺陷（见 §5 M3-10） |

> 说明：M0-3（`LatestSlot` 无 TTL，`core/slots.py` 自 `9edffc9` 未变）与 M0-4（物理缩放仍为工程假设，`config/physics_resolver.py` / `physics_profile.json` 自 `9edffc9` 未变）仍开放，均不构成 M0 退出阻断；M0-4 的实机裁决挂在 M3（§5.1）。**M0-1（拍板取消 `TaskItem`）、M0-5（脏标记双向校验）、M0-6（指令优先级护栏）已关闭；M0-2 为部分关闭——`coerce_failcode` 函数已实现，业务调用点接线待 M1 复核。**

### 1.5 M1 第二批覆盖矩阵（`tests/test_m1_perception.py`，37 用例）

| 指标 | 用例 | 关键断言 / 结论 |
|------|------|------------------|
| M1-3 单槽零积压 | `test_m1_3_single_slot_never_backlogs_after_100_writes`、`test_m1_3_capture_chain_writes_exactly_one_frame_per_grab` | 写 100 帧只留最后 1 帧、`version` 严格 +1、覆盖返回旧帧；采集链 100 次 grab → 恰好 100 次投槽（`frame_seq == 100`），无隐性队列 |
| M1-6 探测分歧 | `test_m1_6_probe_disagreement_is_quantified_and_flagged`（7 组边界：0 / 6.0 / 6.1 / 15.9 / 16.0 / 16.1 / 40）、`..._over_threshold_alert_recall_is_100_percent` | `probe_y_disagreement` 逐帧等于注入差值；≤ `probe_agree_tol_px` 融合、超容差按可信度选边（禁止平均糊过去）、> `probe_disagree_fail_px` 必报 `PROBE_DISAGREE`；持续超阈 100 帧 = 100 次告警（召回 100%） |
| M1-7 失焦/黑屏 | `test_m1_7_black_surface_luma_judge_recall_100_percent`、`..._capture_chain_flags_black_and_bright_frames_correctly`、`..._focus_loss_detected_on_every_transition`、`..._user_yield_is_reported_once_per_transition` | 亮度判据 100/100 召回、100/100 亮帧零误报；采集链黑帧 100/100 标 `is_black`；50 次失焦全检出且持续失焦不重复刷码；让权仅在状态翻转时报一次 |
| M1-9 双跑一致 | `test_m1_9_double_run_produces_identical_snapshots`、`..._snapshot_sequence_covers_key_branches` | 90 帧覆盖 FUSED/FAST/SLOW/DEAD_RECKON/夹边/传送/未知怪 全分支；两遍 `WorldSnapshot` 逐帧 diff = 0、失效码序列相同；并反向确认场景确实走到各分支（防“两边都没跑”的假通过） |
| M1-10 换图 | `test_m1_10_map_change_detected_within_three_frames_and_reanchored`、`..._without_probe_falls_back_to_spawn` | `MAP_CHANGED` 1 帧内出现（满足 ≤3 帧门限）、同图不重复报、重锚到本帧慢线探针且速度清零；无探针时回出生点、`loc_source=none`、`confidence=0` |
| M1-11 坐标不可信 | `test_m1_11_none_coordinates_never_silently_become_zero`（100 次注入）、`..._fail_loudly_downstream`、`..._mobs_unknown_versus_empty_is_distinguishable` | `x/y=None` 原样透传、零 `None→0`；平台密度只按 `platform_id` 统计，不受坐标缺失影响；下游算术直接 `TypeError`；`mobs=()` + `mobs_age_ms=None` 才是“未知”（不冒充清图完成） |
| M0-2 回归（函数级，接线待复核） | `test_m0_2_coerce_failcode_never_raises`（13 组）、`..._coerced_unknown_flows_into_aggregator` | 枚举 / 大小写 / 首尾空白 / 未知串 / `None` / 数字 / `bytes` 全部收敛到枚举，未知落 `UNKNOWN` 且不抛错 |
| M0-5 回归 | `test_m0_5_dirty_flag_and_reasons_must_agree`、`..._dirty_reasons_are_frozen` | 两种不一致组合均 `ValueError`；一致组合正常构造；`dirty_reasons` 冻结为 tuple |

### 1.6 B1 指令安全不变量覆盖矩阵（`tests/test_m1_shell_invariants.py`，15 用例 / 12 条场景）

审查意见 B1：新增安全不变量必须有**正负用例**，否则"校验存在"与"校验生效"无法区分。全部为构造期断言，不改业务代码。

| # | 场景 | 期望 | 用例 |
|---|------|------|------|
| 1-4 | `release_all=True` 且 `desired_holds` / `pulses` / `charge_keys` / `hold_exempt_keys` **任一非空** | `ValueError("release_all=True 时这些字段必须为空")` | `test_release_all_rejects_non_key_fields`（参数化 4 组） |
| 5 | `release_all=True` 且四项全空 | 构造通过，四字段均为 `()` | `test_release_all_with_all_key_fields_empty_is_accepted` |
| 6 | `release_all=True` 携带 `priority` / `trigger_source` / `raw_pin_level` / `issued_at` | 构造通过（元信息不受限，急停必须能带触发源） | 同上 |
| 7 | `release_all=True` 同时违反子集/豁免/guard 规则 | 先报 `release_all` 的错（短路优先，避免误诊） | `test_release_all_short_circuits_before_subset_rules` |
| 8 | `hold_exempt_keys` 非空但 `max_hold_guard_ms=0` | `ValueError("max_hold_guard_ms 必须 > 0")` | `test_exemption_without_guard_is_rejected` |
| 9 | 未声明 `charge_keys` 就豁免 | 先报"只能豁免已声明为 charge 语义的键" | `test_exemption_without_charge_semantics_is_rejected_first` |
| 10 | `max_hold_guard_ms<0`（-1 / -1200） | `ValueError("不得为负")` | `test_negative_guard_is_rejected`、`test_negative_guard_is_rejected_for_any_value`（参数化 2 组） |
| 11 | `max_hold_guard_ms=0` 且无豁免（普通按住） | 构造通过 | `test_zero_guard_without_exemption_is_accepted`、`test_default_command_is_accepted` |
| 12 | 合法 charge（豁免 + `guard=1200` + 合法子集链）/ 脉冲键与按住键不同 | 构造通过 | `test_valid_charge_command_is_accepted`、`test_pulse_and_hold_mix_on_distinct_keys_is_accepted` |

**复用标注（不重复造用例）**：

- `ReplayRecord` 脏标记**双向**校验：已由 `tests/test_m1_perception.py::test_m0_5_dirty_flag_and_reasons_must_agree` 覆盖（`dirty=True` 无原因、`dirty=False` 带原因 两个方向）。
- `coerce_failcode` 六态：已由 `tests/test_m1_perception.py::test_m0_2_coerce_failcode_never_raises` 覆盖，且实测 13 组输入 ⊇ 审查要求的六态（枚举原样 / 精确串 / 空白与大小写 / 未知串 / `None` / 非字符串类型）。
- M0-2 **接线复核**（本次新增 3 条，`tests/test_m1_perception.py`）：`failcodes_from_snapshot` 保序去重、未知诊断名不入 `UNKNOWN`、对端结构损坏或空快照不抛错。复核结论：`ea01020` 的接线点（`runtime/runner.py` 每帧调用）成立，M0-2 置为已关闭。

### 1.7 M1.5 分层与仓库卫生校验（规则进测试，不靠人工 grep）

**① 分层边界 AST 扫描（`tests/test_layer_boundaries.py`，7 用例）**

把 `ui/tests/test_boundaries.py` 的做法推广到两个底座层，规则写死在测试里：

| 规则 | 内容 | 用例 |
|------|------|------|
| 依赖方向 | `capture/` 不得 import `world_model` / `decision` / `skills` / `runtime` / `roadbook` / `memory` / `hardware_shell` / `interrupts` / `consolidator` / `humanize` / `firmware` / `tools` / `ui` / `tests` / `perception` | `test_capture_does_not_import_engine_layers` |
| 依赖方向 | `perception/` 同上，另禁止 `capture` | `test_perception_does_not_import_engine_layers` |
| 互相独立 | 两包不得互为依赖（采集只产帧、感知只读帧） | `test_capture_and_perception_are_mutually_independent` |
| 白名单 | stdlib / 第三方 / 内部依赖逐项登记（`capture`: `mss`；`perception`: `numpy`、`cv2`；内部仅 `core.contracts` / `core.slots` / `core.failcodes`），**新增依赖不登记即红** | 同上两条（"未登记依赖"分支） |
| 感知不写世界坐标 | 禁止 `world_x` / `world_y` 标识符、属性、字面量键，禁止构造 `WorldState` / `WorldSnapshot`（世界坐标是 `world_model` 的唯一职责） | `test_perception_never_writes_world_coordinates`、`test_capture_never_touches_world_coordinates` |
| 反假绿 | 扫描文件数设下限（`capture ≥ 10`、`perception ≥ 15`）；并自检扫描器能识别构造出的违规样本 | `test_scan_scope_is_not_empty`、`test_scanner_detects_known_violations` |

**② 指纹校验强化（`tests/test_m1_persistence.py`，12 用例）**

- 空串 / 纯空格 / `\t\n` / 混合空白 / `None` / 整数 `123` 全部 `ValueError`（`match="physics_signature 必须是非空字符串"`），参数化后每条独立报错，便于定位；
- 合法值 `"  <sig> "` 落库时 strip 归一化；
- 归一化后的指纹必须能直接做 M5 分桶前缀（`make_bucket_key` 后以 `sig|` 开头且 `|` 计数正确）——防止带空格的样本自成孤桶；
- runtime 分流核对：`WorldSnapshot.physics_signature is None` ⇒ 只写黑匣子、`replay_v2` 跳过且 `skip_reason="unwired_physics"` 计入统计（`test_unwired_physics_writes_blackbox_only`、`test_router_skips_replay_and_counts_reason`）；已接线则两路都写；缺 replay sink 时记 `replay_sink_absent` 而非静默丢。

**③ `.gitignore` 校验（证据，2026-12-31 实测）**

```
$ git check-ignore -v data/x.bin models/y.pt a.pt b.onnx replay/r.log
.gitignore:17:data/	data/x.bin
.gitignore:18:models/	models/y.pt
.gitignore:19:*.pt	a.pt
.gitignore:20:*.onnx	b.onnx
.gitignore:26:*.log	replay/r.log

$ git ls-files | 逐个检查体积 > 1MB
（无输出 = 追踪文件中没有 >1MB 的大文件）
```

结论：`data/`、`models/`、`*.pt`、`*.onnx` 四条必需规则全部命中，且无大文件被追踪；另额外命中 `*.log`。规则本身由 `tests/test_repo_hygiene.py`（2 用例）锁定：必需规则缺失即红、否定规则（`!`）不得把权重/数据重新放出。

### 1.8 M2 离线覆盖矩阵（roadbook + skills + decision + humanize + dispatch）

**边界先说清**：本节全部是 L1 离线证据，只证明“实现符合契约与配置常量”，**不证明游戏真的如此**。
实机指标（M2-1/3/5/6/7/8/9）仍按 §4 执行，`teleport_dist` 等未标定项继续按 §1.2 铁律 3 只断言“功能被禁用”。

**① 出站唯一出口与降级（`tests/test_m2_hardware_dispatch.py`，10 用例）**

| 验收要求 | 用例 | 关键断言 |
|----------|------|----------|
| 降级 `cmd_id` 走独立单调空间 | `test_degrade_id_comes_from_injected_monotonic_allocator`、`..._default_allocator_is_independent_of_command_id_space`、`..._allocator_never_goes_backwards_if_caller_ids_are_huge` | 注入分配器起点生效；默认分配器 ≥ `DEGRADE_ID_BASE`；调用方 id 超过起点时自动抬到 `调用方 + 1`；**绝不等于 `cmd_id + 1`** |
| 连续/并发不撞号 | `test_repeated_degradations_get_distinct_increasing_ids`、`test_concurrent_degradation_never_collides` | 同一条越界指令连降两次得 `start`/`start+1`；8 线程 × 50 次分配共 400 个 id 全不重复（撞号 = 降级指令被安全壳当重复丢弃） |
| 正常路径不占降级号 | `test_normal_command_does_not_consume_a_degrade_id` | 通过校验后 `allocator.peek()` 不动，随后真降级仍从起点发号 |
| 分配器构造期校验 | `test_allocator_rejects_negative_start` | 负起点 `ValueError`（否则首次降级即产出非法 id） |
| 降级时间戳取“现在” | `test_degrade_timestamp_is_now_not_inherited` | 注入时钟值生效，且不等于原指令 `issued_at` |
| 归因可区分 | `test_guard_rejection_is_attributed_separately_from_normal_command` | `EmitCause.HOLD_GUARD_REJECTED` + `fallback_of == 原 cmd_id` + `released=True`，普通指令为 `NORMAL`/`released=False`/`fallback_of is None` |
| 降级本体干净 | `test_degraded_command_payload_is_always_clean_release` | `release_all=True`、`priority=RELEASE_ALL_PRIORITY`、四个键字段全空、`trigger_source=SW_CMD` |

**② 烘焙与路书（`tests/test_m2_roadbook.py`，31 用例）**

- 静态地图 dict 往返、越界几何拒绝；运动学解析式（最大跳高 77.006px、同高滞空 0.555s、够不到返回 `None`、向下滞空长于向上）；
- 烘焙确定性（同输入同产物）、种类齐全且 `teleport` 边为 0、期望拓扑、150px 高台不得凭空生边、每条边窗口落在源/目标平台内、`drop_down` 超时不短于自身动作段、目录面与细则面共享字段一致、`edge_id` 唯一且两表同键；
- 本轮新增：`test_book_carries_physics_signature_and_build_time`（指纹与 `built_at` 原样落档）、`test_signature_is_trimmed_not_guessed`（首尾空白裁掉，不猜内容）、`test_same_physics_different_signature_keeps_edges_but_changes_signature`（边可相同但指纹必须可区分，`decision` 靠它判“物理已变”）、`test_safe_rest_spot_falls_back_when_no_platform_qualifies`（无严格候选时退化到可达平台，避免精力耗竭后抽搐）、`test_teleport_below_min_distance_produces_no_edges`（标定值小于最小传送距离 ⇒ 零传送边）。

**③ 技能时序（`tests/test_m2_skills.py`，28 用例）**

| 验收要求 | 用例 | 关键断言 |
|----------|------|----------|
| 下跳三段数值即实测值 | `test_drop_down_constants_are_measured_values_with_derived_frames` | `0.10 / 60ms / 0.08 / 0.25` 秒逐项锁定；帧 `6 / 4 / 5 / 15`；`DROP_TOTAL_SEC=0.24` ⇒ `DROP_TOTAL_FRAMES=14` **由 `sec_to_frames` 派生**（不是手写 6+4+5=15）；空中锁定帧 ≥ 动作总帧 |
| 阶段边界精确到毫秒 | `test_drop_down_phase_boundaries_are_exact` | 0.099 不点跳；0.10 点一次且 `delay_ms=0 / hold_ms=60`；0.159 不重复；0.16 进第三段（只按住「下」）；0.239 仍按住；0.24 全松但**未判完成** |
| 非阻塞蓄力 | `test_charge_is_frame_driven_and_never_blocks` | 0.0/0.1/0.2/0.3 每帧都有意图、`charge_keys=("attack",)`、`outcome is None`；0.4s 才 `COMPLETED` 并清空按键与豁免 |
| 蓄力可抢占 | `test_long_charge_can_be_preempted_without_waiting` | 2900ms 蓄力在 0.15s 被中止，`externally_interrupted=True`，引擎立即 `is_idle` |
| 其余 | 走/跳/爬完成条件、起跳点自靠近、错误起点平台 `PRECONDITION_FAILED`、超时、空中锁定拒跳、冷却、三语义按键、`tap` 连击节拍、无目标/低蓝/蓝量未知放行、时间倒退抛错 |

**④ 决策（`tests/test_m2_decision.py`，25 用例）**

- 五类安全抢占（失焦 / 让权 / 空血 / 换图 / 指纹变化）一律 `release_all` + `PRIO_SAFETY`，且先中止在跑技能；本轮新增 `test_safety_preemption_beats_combat_and_move_on_the_same_frame`：同帧同时满足战斗与转场时安全抢占必须赢且只发一条；
- 唯一出口静态守卫 + 守卫越界自动降级（`|degraded` 标签、只发一条全抬键）；
- 规划四态（move / combat / rest / idle / `move:no_route` 不乱按）；
- 拉黑分级 TTL：超时 `BLACKLIST_TIMEOUT_TTL_SEC=8s`、前置失败 `BLACKLIST_PRECONDITION_TTL_SEC=2s`（本轮新增 `test_precondition_failure_uses_shorter_ttl_than_timeout`，并断言前者严格小于后者）；
- 精力四态（含“还在滑行不算休息”）；行为树 Sequence/Selector/RUNNING；
- **逐帧可复现**：`test_same_seed_reproduces_identical_step_outputs_frame_by_frame` 对整份 `StepOutput`（指令 + 边号 + 状态标签）做 4 帧逐帧相等断言，拟人化开/关各跑一遍，并先断言样本真的产生按键（防“全空输出也一致”的假绿）。

**⑤ 拟人化（`tests/test_m2_humanize.py`，8 用例）**

同种子同抖动、不同种子不同抖动、起手只延后/保持只缩短（20 个种子扫描）、保持时长有硬下限、安全路径与 `release_all` 原样透传且**不消耗随机数**（`rng.draws == 0`，否则随机序列会随安全事件漂移）、身份字段（`cmd_id`/`priority`/`issued_at`/`desired_holds`）不变、负配置项拒绝。

**⑥ 分层边界扩到四个纯逻辑层（`tests/test_layer_boundaries.py`，7 → 18 用例）**

| 规则 | 内容 | 用例 |
|------|------|------|
| 依赖方向白名单 | `roadbook`（`core` / `config.timing` / `memory.geom_bucket`）、`skills`（`core` / `config` / `hardware_shell.guard`）、`decision`（`core` / `hardware_shell.dispatch` / `humanize.modifier` / `roadbook`）、`humanize`（`core`）；未登记依赖即红 | `test_engine_layers_only_depend_on_their_registered_modules`（4 个包各一条） |
| 精确禁令 | `skills` 不得 import `hardware_shell.dispatch`（技能只产 `SkillIntent`）；`roadbook` / `humanize` 不得 import 任何 `hardware_shell` | `test_purity_scanner_detects_known_violations`（自检）+ 上条 |
| 无 IO / 时钟 / 阻塞 | 四个包禁止 import `time/os/io/socket/subprocess/serial/cv2/PySide6/threading/multiprocessing/shutil/requests`，禁止调用 `sleep()` 与裸 `open()`（时间只能取 `WorldSnapshot.captured_at`） | `test_engine_layers_have_no_io_clock_or_sleep`（4 个包各一条） |
| 出站唯一出口 | `decision/` 全包不得出现 `.send()`；且 `manager.py` 必须实测接线 `emit_command()`（防“什么都不发”也算通过） | `test_decision_never_calls_send_directly`、`test_decision_routes_through_emit_command` |
| 反假绿 | 扫描文件数下限（`roadbook 6 / skills 5 / decision 5 / humanize 2`）纳入既有 `test_scan_scope_is_not_empty`；原有 capture/perception 六条规则全部保留 | 既有 7 条 + 新增 11 条 |

**覆盖缺口（明确未覆盖，不在本轮宣称通过）**：

1. **实机时序偏差**（M2-7 `drop_down` 三点 ±1 帧、M2-9 `STUCK` 检出与恢复）——离线只能锁常量与代码路径，落不到真实按键时刻；
2. **真实地图召回/连通性**（M2-1/M2-2）——当前全部使用 `roadbook/synthetic.py` 合成地图，未接真实解包图；
3. **烘焙耗时**（M2-3）——无基准用例；
4. **单边成功率与落点误差**（M2-5/6/8）——需 `ReplayRecord` 实采样本与桶内统计，尚无数据；
5. **`decision` 与真实 `SkillEngine` 的守卫越界路径**——真实技能不会产出越界意图，该分支目前只由假引擎覆盖（`_FakeEngine`），等价于“只验证了降级逻辑，没验证真实意图是否可能越界”。

---

## 2. 指标通用定义

- **成功率**：`成功次数 / 尝试次数`；同时给出 `beta_smooth_rate(成功, 尝试)`（Beta(1,1) 平滑）用于小样本比较。
- **分位数**：`p50 / p95 / p99`，样本量 `n ≥ 200` 才允许报 p99。
- **置信区间**：bootstrap 1000 次重采样；按**桶/会话**聚类重采样，禁止按帧重采样（帧间强相关，会低估方差）。
- **显著性**：配对设计用 McNemar（成功率）/ Wilcoxon signed-rank（连续量）；`p < 0.05`。
- **效应量优先于 p 值**：先看差值 Δ 与其 95% CI，`CI` 跨 0 一律视为“未证明”。
- **样本量下限**：单桶 `n ≥ 30` 才进入统计；全局 `n ≥ 300` 才允许下“优于/劣于”结论。
- **前提必写**：地图、移速/跳跃%、分辨率、帧率、是否开 Overlay、session 数。

---

## 3. M1 感知闭环（capture + perception + world_model）

| ID | 指标 | 阈值 | 测量方法 | 样本量 |
|----|------|------|----------|--------|
| M1-1 | 单帧抓屏耗时 p95 | ≤ 6.0 ms（60Hz 预算 16.67 ms 的 36%） | 黑匣子逐帧埋点，同一进程内单调时钟 | ≥ 3000 帧 |
| M1-2 | 抓屏帧率稳定性 | 有效帧率 ≥ 58 fps，且 1 分钟内 `>33ms` 的间隔 ≤ 0.5% | 黑匣子 `FramePacket.frame_seq` 差分 | 连续 10 分钟 |
| M1-3 | 单槽积压 | `consumer.version` 与最新 `version` 差值 ≤ 1 的帧占比 ≥ 99.9%，积压（差值 > 2）次数 = 0 | `LatestSlot.version` 采样 | ≥ 3000 帧 |
| M1-4 | 水平定位误差 | 静止：p95 ≤ 1 px；匀速移动：MAE ≤ 2 px | 与录制视频逐帧人工标注真值对比 | ≥ 500 帧 / 3 张图 |
| M1-5 | VR 夹边误判 | 误夹边率 ≤ 0.1%，漏夹边率 ≤ 0.5% | 到达地图左右边界的标注片段 | ≥ 200 次边界事件 |
| M1-6 | 探测分歧告警 | `probe_y_disagreement` 超阈时 `PROBE_DISAGREE` 召回 100%、误报 ≤ 2% | 注入分歧的合成序列 + 实机片段 | ≥ 100 次注入 |
| M1-7 | 失焦/黑屏检测 | `INPUT_UNFOCUSED` / 黑屏帧（`is_black`）召回 100%，误报 = 0 | 人为切窗/遮挡/最小化 | 各 ≥ 50 次 |
| M1-8 | 感知快/慢线时延 | 快线 p95 ≤ 4 ms，慢线 p95 ≤ 30 ms | 埋点 | ≥ 1000 帧 |
| M1-9 | 离线回放一致性 | 同录制 + 同标定 + 同模型 ⇒ 逐帧 `WorldSnapshot` diff = 0（浮点按位相等） | `replay_v2` 双跑比对 | 3 段 × 60 s |
| M1-10 | 地图切换识别 | `MAP_CHANGED` 检测延迟 ≤ 3 帧，漏报 0 | 换图片段 | ≥ 20 次 |
| M1-11 | 不可信怪物坐标处置（对齐 T5：`MobEntity.x/y` 可为 `None`） | 含 `x is None` 或 `y is None` 的帧：目标选择必须**显式跳过或降级**；「把 `None` 当 0 参与计算」次数 = 0（构造期已让下游算术直接 `TypeError`，此处验运行期无绕过路径）；同时记录「坐标不可信目标占比」作为基线指标，阈值在 M1 首轮实测后回填 | 注入 `None` 坐标的合成序列（≥ 100 次）+ 贴边/半身出屏/遮挡实机片段 | ≥ 100 次注入 / 实机 ≥ 500 帧 |

退出判据：M1-1~M1-11 全达标，且 L2 回放 0 分叉。

### 3.1 M1 契约优先级规则（审查员 L2/L3 裁定，2026-12-31）

两条都是**安全语义**，必须在 M1 就锁死：M1 只做契约层/离线可判定性验收，实机时序验收落在 M3（M3-1/M3-2/M3-3）。理由很简单——时序指标没有语义前提就是空谈，M3 测「抬键多久」之前得先确定「该不该抬」。

| 规则 | 裁定内容 | M1 验收口径（离线/契约层） |
|------|----------|----------------------------|
| **L2 `release_all` 优先级最高** | 任何场景（charge 豁免中、Longest-Hold 未到期、多个 hold 并存、有脉冲排队）下，`release_all=True` 的指令必须**立即释放全部按键**；不得被任何豁免/守卫拦截，也不得“等下一次指令再释放” | 合成指令序列 ≥ 100 组（charge 按住 + 高 `max_hold_guard_ms` + 并发 hold + 未到期脉冲）：`release_all` 之后的期望状态恒为「全部抬键」，期望/实际 diff = 0；L2 回放 0 分叉 |
| **L3 强制抬键优先于 `charge` 豁免** | `max_hold_guard_ms` 是**硬上限**：按住时长超过 guard 必须强制抬键，`charge_keys` / `hold_exempt_keys` **不能突破**；豁免只免除「常规 Longest-Hold 误杀」，不免除上限 | 离线序列：按住至 guard+1 帧时，理想输出必须为抬键，0 组出现「仍在按住」；反向：合法蓄力（≤ guard）误杀次数 = 0 |

> 待 core 裁定（M1 评审前给结论）：`max_hold_guard_ms = 0` 的语义是「无上限」还是「未声明」。若裁定「无上限」，则 charge 指令必须显式给非零 guard，否则 L3 恒不可满足；若裁定「未声明即非法」，则应在 skills 侧构造点做校验。本文按「charge 指令必须显式非零 guard」预留验收口径。

### 3.2 M1 验收状态与实机待补测清单（@ `7c66428`）

**已达成（离线可判定，证据见 §1.5）**

| 指标 | 状态 | 一句话证据 |
|------|------|-----------|
| M1-3 单槽积压 | ✅ 已达成 | 写 100 帧零积压；采集链 grab ↔ 投槽 1:1 |
| M1-6 探测分歧 | ✅ 已达成 | 7 组边界正确；持续超阈 100 帧 → 100 次告警 |
| M1-7 失焦/黑屏 | ✅ 已达成（离线层） | 亮度判据 100/100；采集链黑帧 100/100；失焦/让权逐次告警 |
| M1-9 回放一致 | ✅ 已达成（离线双跑） | 90 帧全分支 `WorldSnapshot` diff = 0 |
| M1-10 换图 | ✅ 已达成 | 1 帧内报 `MAP_CHANGED`（≤3 帧门限），重锚与清零正确 |
| M1-11 坐标不可信 | ✅ 已达成 | 100 次 `None` 注入，零 `None→0` 静默转换 |

**待实机（L3，本轮无法离线证明，禁止用假数据代替）**

| 指标 | 待补前提 | 建议采集方式 | 判定 |
|------|----------|--------------|------|
| M1-1 抓屏耗时 | 真窗口 + 真实 DXGI/GDI 后端（`capture/backends/*` 已就绪） | 黑匣子逐帧埋点，分后端各出一份 | p95 ≤ 6.0 ms |
| M1-2 帧率稳定性 | 同上，连续 10 分钟 | `FramePacket.frame_seq` 差分 | 有效帧率 ≥ 58 fps；`>33ms` 间隔 ≤ 0.5% |
| M1-4 定位精度 | 人工标注真值 ≥ 500 帧 / 3 张图 | 静止段 + 匀速段分别统计 | 静止 p95 ≤ 1 px；匀速 MAE ≤ 2 px |
| M1-5 VR 夹边 | 到达左右边界的标注片段 ≥ 200 次 | 边界事件逐一核对 | 误夹 ≤ 0.1%；漏夹 ≤ 0.5% |
| M1-8 感知时延 | 真模型/真后端 + `hub` 埋点 | 快线/慢线各 ≥ 1000 帧 | 快线 p95 ≤ 4 ms；慢线 p95 ≤ 30 ms |

补充说明：

- M1-7 本轮验证的是**采集层亮度判据 + 采集链标记**；感知层 `sentinel` 的 `BLACK_SCREEN → SENSOR_LOST` 已有单测（`tests/test_perception_fast.py`），但"连续黑屏到告警"的端到端时延仍需实机确认。
- M1-9 的"同标定"在离线用同一份 `WorldModelConfig` 表达；实机需用同一份 calib JSON（`perception/calib/calib_win10_1280x720_100pct_default.json`）再跑一遍确认。
- **实机项未完成前，M1 不得标记“整体通过”**（当前状态：L1 离线 6 项达成，L3 五项待补）。

---

## 4. M2 路书与执行（roadbook + skills + decision）

### 4.1 阶段 A 烘焙质量

| ID | 指标 | 阈值 | 方法 |
|----|------|------|------|
| M2-1 | 平台/梯子识别召回 | ≥ 98%；误检 ≤ 2 个/图 | 3 张图人工标注全量核对（逐图给混淆矩阵） |
| M2-2 | 连通性正确率 | 100%（不允许错边进入 `EdgeBook`） | 人工对着地图逐边核对 |
| M2-3 | 烘焙耗时 | 单图 ≤ 10 s（低频操作，但用户感知明显） | 计时 |
| M2-4 | 未标定项使用 | `teleport` 边数量 = 0（`teleport_dist` 未标定期间），除非 `EdgeSpec` 中显式标注保守值并记录 | 产物审计：`EdgeBook.teleport_edges()` 必须为空 |

### 4.2 执行成功率

| ID | 指标 | 阈值 | 方法 |
|----|------|------|------|
| M2-5 | 单图到点成功率 | 20 次连续循环 ≥ 18 次（≥ 90%），无单次卡死 > 10 s | 实机 |
| M2-6 | 单边成功率（按桶） | 每个 `{physics_signature}\|{geom_key}` 桶成功率 ≥ 90%（`n ≥ 20`） | `ReplayRecord` 统计 |
| M2-7 | `drop_down` 三段时序偏差 | 三个时间点各 ≤ ±1 帧（16.7 ms），20 次采样 100% 命中 | 硬件侧打点 |
| M2-8 | 落点误差 | `p95 ≤ landing_tolerance_px`（当前未标定 ⇒ 先用 `p95 ≤ 8 px` 作为临时门槛，标定后替换） | 落地帧世界坐标 vs `landing_range` |
| M2-9 | 卡住处置 | `STUCK` 检出延迟 ≤ 1.0 s，3 s 内自恢复率 ≥ 90% | 人为注入卡墙场景 ≥ 20 次 |

退出判据：M2-5 与 M2-6 同时达标，且 M2-2 = 100%。

---

## 5. M3 安全与拟人化（hardware_shell + humanize + interrupts + 黑匣子）

| ID | 指标 | 阈值 | 方法 |
|----|------|------|------|
| M3-1 | 看门狗抬键 | 指令断流后 ≤ 0.4 s + 1 帧（≈417 ms）内全部抬键，20/20 | 硬件电流/示波器实测，非日志自证 |
| M3-2 | Longest-Hold / guard 硬上限 | 单键按住超 `max_hold_guard_ms` 必抬键（**含 `charge` 豁免键**，见 §3.1 L3）；合法蓄力（≤ guard）误杀次数 = 0 | 20 次篡改指令注入 + charge 超 guard 注入 |
| M3-3 | `release_all` 延迟（§3.1 L2 的时序落地） | 决策发出 → 物理全释放 ≤ 50 ms，且在 charge 按住中同样成立 | 示波器 |
| M3-4 | `cmd_id` 幂等 | 同一 `cmd_id` 重发 100 次，物理只执行 1 次 | 硬件计数 |
| M3-5 | 拟人化单调不提速 | 同种子逐帧 diff = 0；动作间隔不低于物理可达上限（不允许“加速”）；间隔分布与人类样本 KS 检验 `p ≥ 0.05` | 人类样本 ≥ 2000 次动作 |
| M3-6 | 测谎/外部干扰 | 断连/超时检测 ≤ 1 帧，`LIE_DETECT` 召回 100%，暂停动作 0 残留按键 | 拔线 ≥ 20 次 |
| M3-7 | 失焦让权 | 失焦到全释放 ≤ 2 帧；恢复需显式确认（自动恢复次数 = 0） | 50 次切窗 |
| M3-8 | 黑匣子完整性 | 60 s 滚动窗口内掉帧 = 0；任意一段可 100% 重建 `WorldSnapshot` 序列 | 10 段抽查 |
| M3-9 | 物理缩放规则裁决 | 见 §5.1；不通过则改实现，规则与文档同改 | 实测 |
| M3-10 | 指令合法性护栏（构造期，对齐 N2 互斥校验） | 所有 `ShellCommand` 只在单一构造点生成；非法组合（`hold_exempt_keys ⊄ charge_keys`、`charge_keys ⊄ desired_holds`、`pulses ∩ desired_holds ≠ ∅`）100% 在构造期被拒绝、运行期出现 0 例；审计发现任何 `try/except ValueError` 把拒绝吞掉 ⇒ 直接判缺陷 | 构造点审计（全仓应只有 1 处，覆盖全部构造点）+ 静态扫描 + 20 次非法组合注入 |

### 5.1 物理缩放假设的实测裁决（M3 必做，否则 M5 A/B 不可信）

被测假设（来自 `config/physics_resolver.py`）：

1. `speed_pct` 线性缩放 `max_speed` 与 `climb_speed`（同一斜率）；
2. `jump_pct` 线性缩放 `jump_speed`；
3. `gravity`、`drag_accel`、`push_accel`、`obs_lag` 不随 UI 百分比变化。

测试方法（每档 ≥ 30 次，档位 100/110/120/140/150/200%）：

- 平地水平位移测 `max_speed`（用 60Hz 帧差分取稳态平台段）；
- 爬梯稳定段测 `climb_speed`；
- 单跳顶点高度 `h = v²/(2g)` 反解 `jump_speed`，并用上升段时间 `t_up = v/g` 交叉验证 `gravity`；
- 判定：线性拟合 `R² ≥ 0.98` 且 6 档预测误差 ≤ 3%；`gravity` 各档极差 ≤ 2%。

裁决：任一不成立 ⇒ 属**核心架构缺陷**，退回修正 `physics_resolver.py` 与本文 §1.4 M0-4；测试同步更新。

---

## 6. M4 记忆与巩固（memory + consolidator 候选流水线）

| ID | 指标 | 阈值 | 方法 |
|----|------|------|------|
| M4-1 | `replay_v2` schema 合法率 | 100%（缺失 `physics_signature`/`geom_key`/`dirty` 即非法） | 全量校验脚本 |
| M4-2 | 样本门槛生效 | `BUCKET_MIN_SAMPLES=3` 以下桶下发参数次数 = 0 | 代码审计 + 运行日志断言 |
| M4-3 | 指纹隔离 | 换移速/跳跃后，旧指纹桶参与决策次数 = 0 | 运行日志断言（桶键前缀比对） |
| M4-4 | 人工确认 | 未经确认入库条数 = 0（有确认记录才允许写长期库） | 入库流水审计 |
| M4-5 | 脏样本拦截 | `dirty=True` 样本进入候选池条数 = 0 | 候选池重算比对 |
| M4-6 | EMA 更新一致 | 桶内参数在线更新结果与离线重算 diff = 0（`BUCKET_EMA_ALPHA=0.3`） | 双算比对 |

---

## 7. M5 产品化 + 离线巩固器 A/B 口径（核心章节）

### 7.1 产品化指标

| ID | 指标 | 阈值 | 方法 |
|----|------|------|------|
| M5-1 | 开箱即用 | 全新 Windows 机器（无 Python 环境）从安装到首次启动 ≤ 10 分钟，命令行操作次数 = 0 | 3 名非技术用户实测观察 |
| M5-2 | Dashboard 租约让权 | UI 心跳丢失 2.5 s（`DASHBOARD_LEASE_GRACE_SEC`）内让权，20/20 | 杀进程实测 |
| M5-3 | 参数热更新原子性 | 100 次热更新全部落在“站稳边界”，动作中断次数 = 0 | 日志断言 |
| M5-4 | Overlay 零开销 | 关闭时引擎打包耗时增量 < 0.05 ms；B 档绘制 ≤ 4 ms | A/B 交替各 10 分钟 |
| M5-5 | 崩溃可诊断 | 任何异常退出都产出黑匣子 + `FailCode`，无“静默死亡” | 故障注入 20 次 |

### 7.2 离线巩固器 A/B：`physics_only` vs `with_priors`

**目的**：用数据回答“跨图/跨 session 的先验（`global_prior` + `skill_lib_residual`）到底比纯物理底座更好吗”，而不是“加了先验应该更好”。

**组别定义**

| 组 | 参数来源 | 说明 |
|----|----------|------|
| A：`physics_only` | 仅 `physics_base`（`ResolvedPhysics` 缩放后的物理底座） | 等价于把桶经验全部清空，纯物理外推 |
| B：`with_priors` | `physics_base` + 桶先验（`global_prior` → `skill_lib_residual` 残差叠加） | 即 M4 产出的候选参数 |

A/B 必须**对同一批输入双跑**：同 replay 片段、同 `rng_seed`、同 `SkillKeySpec`、同 `dash` 配置。**禁止**用“不同时间段的数据”分别代表 A 和 B（时间混杂，结论无效）。

**样本筛选（硬性，缺一不可；逐条落审计日志）**

1. `ReplayRecord.dirty == False`（`dirty_reasons` 必须为空）；
2. `ReplayRecord.external_interference == False`，且该样本及其前后 2 s 窗口内不含 `SERIAL_DISCONNECT` / `USER_YIELDED` / `LIE_DETECT` / `SENSOR_LOST` / `MAP_CHANGED`；
3. **非主动休息**：`rest_state == RestState.ACTIVE`（排除 `REST_PENDING` / `RESTING` / `RECOVERING`），且 `energy ≥ 0.30`；
4. 该样本所属边在 `EdgeBook` 中存在且非 `teleport`（`teleport_dist` 未标定，不得混入）；
5. 样本必须来自**与先验来源不同 session**（防自证；session 级切分，禁止按帧切分）；
6. 目标 `MobEntity.x/y` 任一为 `None` 的样本不计入 A/B（坐标不可信 ⇒ 落点判定缺真值，只会给 A/B 添噪声）；剔除条数与原因分布写入 `corpus`。

**分桶口径**

- 统计单位是桶：`{physics_signature}|{geom_key}`（与 `memory.geom_bucket.make_bucket_key` 一致，可无损拆回两段）。
- **不跨桶合并**：不同 `physics_signature` 的样本永不混算（换移速即换桶）。
- 入统门槛：单桶 `n ≥ 30`（`BUCKET_MIN_SAMPLES=3` 只管下发，A/B 统计要更高门槛）；纳入统计的桶数 ≥ 10 且覆盖 ≥ 3 张图。

**指标**

| 类型 | 指标 | 定义 |
|------|------|------|
| 主指标 | 边执行成功率 | 落点在 `EdgeSpec.landing_range` 内且未超时 = 成功；同时报原始成功率与 `beta_smooth_rate` 平滑值 |
| 次指标 | 落点误差 p95 | `|实际落点 - takeoff_window 理想落点|` |
| 次指标 | 超时率 | `SkillExitReason.TIMEOUT` 占比 |
| 次指标 | 平均执行耗时 | `finished_at - issued_at` p50 |

**统计与判定**

1. 配对检验：同桶内 A/B 逐样本配对 ⇒ 成功率用 McNemar，连续量用 Wilcoxon signed-rank。
2. 效应量：`Δ = 成功率(B) - 成功率(A)`，bootstrap（按桶聚类，1000 次）给 95% CI。
3. 通过条件（全部满足）：
   - 全局 `Δ ≥ +3.0 pp` 且 CI 下界 > 0；
   - 合格桶中 `Δ < -3.0 pp` 的“显著变差桶”占比 ≤ 20%；
   - 纳入统计的样本覆盖该批合格样本 ≥ 80%（避免“只挑好桶”）；
   - L2 回放对 B 组同样 0 分叉。
4. 拒绝条件（任一满足即结论“不采用 B”）：全局 Δ 的 CI 跨 0；或显著变差桶占比 > 20%；或样本量不达标（此时结论只能写“数据不足”）。
5. 逐桶回退：即使全局通过，若某桶 `Δ < -3.0 pp` 且 `p < 0.05`，该桶保留 `physics_only`，在 `ab_report.json` 中标记 `verdict=per_bucket_reject`。

**输出物 `ab_report.json`（每次 A/B 必产出，供人工确认）**

```json
{
  "generated_at": "单调秒时间戳",
  "corpus": {"sessions": 0, "samples_total": 0, "samples_eligible": 0, "filter_version": "m5-ab-v2"},
  "buckets": [
    {
      "bucket_key": "<physics_signature>|<geom_key>",
      "n": 0,
      "success_a": 0.0,
      "success_b": 0.0,
      "beta_a": 0.0,
      "beta_b": 0.0,
      "delta_pp": 0.0,
      "ci_lo_pp": 0.0,
      "ci_hi_pp": 0.0,
      "p_value": 0.0,
      "verdict": "accept | reject | insufficient"
    }
  ],
  "global": {"delta_pp": 0.0, "ci_lo_pp": 0.0, "ci_hi_pp": 0.0, "negative_bucket_ratio": 0.0},
  "decision": "adopt_priors | keep_physics_only | insufficient_data"
}
```

**报告纪律**：A/B 结论必须同时写清 `n`、桶数、session 数、地图清单、移速/跳跃%、筛选后丢弃的样本数与丢弃原因分布。只报成功率不报丢弃原因 = 不合格报告。

---

## 8. 异常边界排雷矩阵（每个里程碑都要回归一遍）

| 场景 | 期望行为 | 关联 FailCode | 测试层 |
|------|----------|---------------|--------|
| 脱图（角色飞出可行走区域） | 立即停键 + 重定位，不盲目继续走 | `BOUNDS_REJECTED` / `STUCK` | L2 + L3 |
| 断线/游戏崩溃 | 全键释放，进入安全暂停 | `SERIAL_DISCONNECT` / `SENSOR_LOST` | L3 |
| 窗口失焦 / 用户抢键 | 让权暂停，恢复需确认 | `INPUT_UNFOCUSED` / `USER_YIELDED` | L3 |
| 黑屏 / 遮挡 | 不基于黑帧决策 | `SENSOR_LOST` | L1 + L3 |
| 掉帧（> 33 ms） | 单槽只留最新帧，不排队 | —（脏标记） | L2 |
| 换图 | 重烘焙路书、换桶 | `MAP_CHANGED` | L2 |
| 换移速/跳跃% | `physics_signature` 变、旧桶不参与 | —（指纹隔离） | L1 + L4 |
| 卡墙 / 单向平台误判 | 3 s 内自恢复 | `STUCK` | L3 |
| 绳索顶部/底部判定 | 不越界、不空跳 | `STUCK` | L3 |
| 蓄力技能被外部打断 | 主动释放，不留按住键 | `LIE_DETECT` | L3 |
| 满血怪群 + 低 MP | 不使用超预算技能 | —（`SkillExitReason.LOW_MP`） | L2 |
| 怪物坐标不可信（`MobEntity.x/y is None`） | 该目标显式跳过/降级，绝不拿半个坐标算落点 | —（类型收紧，禁止静默默认值） | L1 + L3 |
| 指令组合非法（脉冲 ∩ 按住、豁免越权、charge 未按住） | 构造期即 `ValueError` 拒绝，不进入安全壳 | —（构造期护栏） | L1 |

---

## 9. 缺陷上报模板（退回核心架构时必须带齐）

```
【严重度】阻断 / 严重 / 一般
【模块】core / skills / decision / perception / world_model / hardware_shell …
【现象】一句话结论（发生了什么，影响多大）
【复现步骤】1. … 2. … 3. …
【证据】pytest 用例名 / replay 文件路径 / 黑匣子路径 / 关键日志行（含时间戳）
【样本量】n = …，失败率 = …
【已排除】我验证过哪些假设不成立
【建议修复点】文件:行号（若已定位）
```

> 测试侧只提交上述模板，不动业务代码；修复后由测试侧复跑对应用例 + L2 回归，回归全绿才算关闭。

---

## 10. 变更记录

| 日期 | 版本 | 变更 | 触发 |
|------|------|------|------|
| 2026-12-31 | v1.0 | 建立 M1~M5 量化验收口径；M5 A/B 口径定稿（`physics_only` vs `with_priors`）；M0 基线 173 passed 落档 | M0 验收（commit `9edffc9`） |
| 2026-12-31 | v1.1 | 基线改为 `4adaa20` + 194 passed（`test_m0_contracts` 48 / `test_m0_smoke` 146）；M0-6 标记已关闭（`6d270a6` 关闭、`4adaa20` 加固 `pulses`/`desired_holds` 互斥），M0-1~M0-5 复核仍开放；新增 M1-11（`MobEntity.x/y` 可为 `None` 的处置口径）、M3-10（指令合法性构造期护栏）、§8 两行异常场景；A/B 新增第 6 条筛选（剔除目标坐标不可信样本），`filter_version` 升 `m5-ab-v2`；字段快照升版判据改为引用 `ARCHITECTURE_V2 §4.1` | M0.1 复审（`6d270a6`、`4adaa20`） |
| 2026-12-31 | v1.2 | M0-1 关闭（正式取消 `TaskItem` 契约，跨模块交互统一走 `EdgeBook` + `SkillRequest`/`SkillOutcome` + `StepOutput`，M2 多步队列用包内私有结构）；新增 §3.1 契约优先级规则（L2 `release_all` 最高、L3 guard 硬上限优先于 `charge` 豁免）并给出 M1 离线验收口径；同步 §5 M3-2/M3-3 阈值表述；`max_hold_guard_ms=0` 语义列为待 core 裁定 | 2026-12-31 拍板（取消 `TaskItem`）+ 审查员 L2/L3 裁定 |
| 2026-12-31 | v1.3 | 基线改为 `7c66428` + **363 passed**（连跑 3 次一致）；新增 §1.5 M1 第二批覆盖矩阵（`tests/test_m1_perception.py` 37 用例：M1-3/6/7/9/10/11 + M0-2/M0-5 回归）；新增 §3.2 M1 验收状态与实机待补测清单（M1-1/2/4/5/8）；M0-2（`coerce_failcode`）、M0-5（`ReplayRecord` 脏标记双向校验）标为已关闭；`test_latest_applies_precise_action_age_gate` 改为注入可控时钟（消除全量偶发抖动）；上报门禁缺口：`testpaths=["tests"]` 导致 `ui/tests` 76 项不参与全量 | M1 第一批合入（`7c66428`）+ UI 侧抖动反馈 |
| 2026-12-31 | v1.4 | 全量基线 **454 passed**（`tests/` 378 + `ui/tests` 76，`testpaths` 已补全，上一版上报的门禁缺口关闭）；新增 §1.6 B1 指令安全不变量覆盖矩阵（`tests/test_m1_shell_invariants.py` 15 用例 / 12 条场景，含 `release_all` 互斥四组反例、豁免必须正 guard、负 guard、零 guard 无豁免正例、短路优先）；M0-2 改为「函数已实现、调用点接线待 M1 复核」（全仓仅定义处与测试调用）；标注 `dirty` 双向校验与 `coerce_failcode` 六态复用既有用例 | 审查意见 B1 |
| 2026-12-31 | v1.5 | 基线 **457 passed**（`tests/` 381 + `ui/tests` 76）；M0-2 复核完成并置 ✅ **已关闭**（函数 `7c66428` + 接线 `ea01020`，唯一调用点 `runtime/adapters.failcodes_from_snapshot` 由 `runner` 每帧调用；新增 3 条接线用例：保序去重、未知诊断名不冒充 `UNKNOWN`、对端损坏不抛错）；门禁缺口确认由 `ea01020` 修复 | 审查意见 B1 + M0-2 接线复核 |
| 2026-12-31 | v1.6 | M1.5 验证轮：基线 **517 passed**（`tests/` 441 + `ui/tests` 76），感知/采集子集 168 passed 无回归；新增 §1.7（分层 AST 扫描推广到 `capture/`、`perception/` + 感知不写世界坐标 + 扫描器自检；指纹空白/非字符串拒绝与归一化可用于分桶；`.gitignore` 四条规则 `git check-ignore` 证据 + 无 >1MB 追踪文件）；新增 `tests/test_layer_boundaries.py`（7）、`tests/test_repo_hygiene.py`（2），强化 `tests/test_m1_persistence.py`（12） | M1.5 验证轮任务单 |
| 2026-12-31 | v1.7 | M2 离线验证轮：基线 **715 passed**（`tests/` 618 + `ui/tests` 97）；新增 §1.8 M2 离线覆盖矩阵（dispatch 降级三修正 + 烘焙/时序/抢占/拉黑/双跑一致 + 分层扫描扩到 `roadbook`/`skills`/`decision`/`humanize`）；本轮测试侧新增 25 项：`test_m2_hardware_dispatch` +3（并发 400 id 不撞号、正常路径不占降级号、负起点拒绝）、`test_m2_roadbook` +5（指纹/构建时间绑定、空白裁剪、同物理异签名、安全休息点退化分支、标定值小于最小传送距离零边）、`test_m2_skills` +3（三段秒值与帧派生、阶段边界逐毫秒、charge 逐帧非阻塞与可抢占）、`test_m2_decision` +3（同帧安全抢占压过战斗+转场、前置失败 2s/超时 8s 分级 TTL、`StepOutput` 逐帧双跑一致）、`test_layer_boundaries` +11（四层依赖白名单 + 无 IO/时钟/`sleep` + `decision` 禁 `.send()` 且必接线 `emit_command()`）；§0 M2 状态改为 🟡 离线部分通过并列出实机待补项；§1.8 末尾登记 5 条明确覆盖缺口（实机时序、真实地图、烘焙耗时、成功率/落点、真实引擎越界路径） | M2 验证轮任务单 |

维护规则：任何阈值调整必须写进本表并说明“为什么原阈值不成立 + 新阈值的实测依据”。
