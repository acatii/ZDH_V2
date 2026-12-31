"""ui：桌面客户端（Dashboard / 配置向导 / Overlay / 告警）的唯一入口包。

铁律（与 ``docs/UI_AND_OVERLAY_SPEC.md`` §2.3、§16.1 逐条对齐）：

1. **依赖只向下**：允许 import 标准库、``core.contracts``（契约）、``config``（常量/物理底座）；
   禁止 import 任何引擎实现（decision / skills / roadbook / perception / runtime / world_model 内部逻辑）。
2. **引擎不反向依赖 UI**：引擎进程不得 import 本包，也不得 import PySide6；
   本包对 Qt 的依赖只允许出现在视图层，并且必须惰性导入。
3. **协议层是纯数据**：``ui.protocol`` 只做数据结构 + 校验，零 IO、零线程、零定时器。
   “什么时候续租 / 什么时候读遥测”由 M1 的 Controller 用 QTimer 驱动，
   因此本层可以完全无头测试，也能被回放/自检复用。
4. **Overlay 是纯旁路**：``ui.overlay`` 只读遥测，不发命令、不续租；
   关闭时必须让引擎侧回到“零订阅者 = 零打包”的状态（见 ``ui.protocol.telemetry``）。
"""

from __future__ import annotations

__all__ = ["protocol", "overlay", "theme"]
