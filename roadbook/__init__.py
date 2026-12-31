"""roadbook：阶段 A 路书预烘焙。

内容：
- `static_map`：静态地图中间格式（平台/梯子/传送门，纯数据 + 显式读写）；
- `kinematics`：抛体/攀爬/行走的纯函数解算（窗口与滞空的唯一公式来源）；
- `baker`：静态地图 + 物理底座 → 只读 `EdgeBook`（目录面 + 细则面 + 安全休息点）；
- `router`：目录面上的 Dijkstra 选边（确定性、尊重拉黑）；
- `synthetic`：合成地图构造器（离线验证与单测的几何输入）。

依赖边界：只依赖 `core` / `config` / `memory`（只读几何键），禁止依赖 `runtime`、`skills`、
`decision`。本包零 IO 副作用（除 `static_map` 的显式读写函数外），零时钟、零随机。
"""
