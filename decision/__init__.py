"""decision：值班经理（行为树优先级链 + 精力大周期 + 临时拉黑 TTL）。

内容：
- `energy`：精力大周期状态机（ACTIVE / REST_PENDING / RESTING / RECOVERING）；
- `blacklist`：带 TTL 的临时拉黑簿（边 / 平台）；
- `tree`：极简同步行为树节点（Sequence / Selector / Condition / Action）；
- `manager`：优先级链 → `SkillRequest` → 技能意图 → `ShellCommand` → `emit_command()`。

依赖边界：
- 只读 `roadbook` 的 `EdgeBook` / `router`，**不 import `skills` 的任何实现**
  （通过本模块内定义的 `SkillEnginePort` / `IntentView` 结构协议交互，引擎实例由 runtime 注入）；
- 所有出站指令必须经 `hardware_shell.dispatch.emit_command()`（唯一出口，禁直连 `sender.send()`）；
- 零 IO、零时钟（时间全部取 `WorldSnapshot.captured_at`）、零 `sleep`。
"""
