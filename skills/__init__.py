"""skills：原子技能状态机。

内容：
- `base`：`SkillIntent`（技能唯一产物）+ `AtomicSkill`（enter/advance/finish/abort 骨架）；
- `motion`：走 / 跳上 / 跳越 / 爬绳 / 下跳（`drop_down` 三段时序 + 空中锁定）；
- `attack`：`tap` / `hold` / `charge` 三语义 + 连击步进 + 非阻塞蓄力；
- `engine`：唯一持有“当前技能”的调度器（受理/抢占/冷却/空中锁定）。

依赖边界：只依赖 `core` / `config`，以及 `hardware_shell.guard` 的守卫规划函数
（`plan_hold_guard` 是守卫上限的唯一实现，禁止在此另算一份）。技能**不产生 `ShellCommand`**，
只产出 `SkillIntent`；`cmd_id`、优先级与唯一出口 `emit_command()` 属于 decision。
"""
