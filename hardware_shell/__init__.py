"""hardware_shell：硬件安全壳（幂等 cmd_id、Longest-Hold、400ms 看门狗、release_all 兜底、回执回填预测）；只依赖 core、config，禁止依赖 decision。

对齐的固件是 **Leonardo HID 1.3.1 的 ASCII 行协议**（`docs/reference/firmware/leonardo_hid.ino`）：

- ``ascii_protocol``：线上命令 `D:/U:/P:/R/H/V/DIAG?` 的编码与回包解析（键名、行宽、脉冲钳位）；
- ``transport``：串口端口协议 + 固件行为仿真 `MockFirmwareTransport`（无硬件闭环回归用）；
- ``shell``：`AsciiShell`（`CommandSender` 实现）——影子态差分、100ms 心跳、host 侧 Longest-Hold、退出必发 `R`；
- ``dispatch``：所有出站指令的唯一出口（守卫上限校验 + 降级归因）；
- ``guard``：按键守卫数值上限。

**能力缺口以固件为准，不做伪装**：1.3.1 没有 `cmd_id`、没有逐条 ACK、没有单键
`hold_deadline`、没有 `renew_hold`、没有鼠标命令。因此"单键按住上限"由 host 侧执行，
文档 §11.5 已把由此产生的风险登记为"M3 决策项"。
"""

from __future__ import annotations
