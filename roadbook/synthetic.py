"""合成地图构造器：给烘焙器与单测一份“几何可控、物理可解算”的输入。

为什么住在 `roadbook/` 而不是 `tests/`：
阶段 A 的烘焙规则必须在**没有真实客户端、没有像素标定**的前提下被验证，合成地图是这种验证的
最小载体。放进来之后，离线调试（tools）、单测、回放都能复用同一份坐标；若放在 tests 里，
tools 想复用得反过来 import tests（依赖倒置）。

地图几何是按 `config/physics_profile.json` 的实测 7 项反推出来的，每块平台都对应一条
明确的“该有边 / 不该有边”断言：
- 最大跳高 = jump_speed^2 / (2*gravity) = 555^2 / 4000 ≈ 77px；
- 同高滞空 = 2*jump_speed/gravity ≈ 0.555s，满速水平可达 ≈ 69px；
- 因此“上跳 70px”“同高跨 40px 缺口”可行；“上跳 150px”“跨 60px 缺口”不可行
  （不可行的那些**故意留在图里**，用来证明烘焙器会拒绝而不是把边烘坏）。
"""

from __future__ import annotations

from roadbook.static_map import Ladder, Platform, Portal, StaticMap

SYNTHETIC_MAP_ID = "synthetic_m1"

# 地图边界（px）：y 向下为正，故 y_min 是画面最上方。
SYNTHETIC_BOUNDS: tuple[float, float, float, float] = (-50.0, 1000.0, 200.0, 520.0)

# 平台 id 语义（测试里按名字取，避免满屏魔法数字）
PLATFORM_GROUND = 0  # 出生地面
PLATFORM_BRIDGE = 1  # 与出生地面同高的窄桥：唯一“零风险出边”的平台（休息点）
PLATFORM_EAST = 2  # 地面向东延展（与桥同高，可走过去）
PLATFORM_UPPER = 3  # 出生地面上方 70px：可原地跳上去
PLATFORM_LADDER_TOP = 4  # 东侧 150px 高台：只能靠梯子上去
PLATFORM_EAST_FAR = 5  # 东侧再远 40px 缺口：可跨
PLATFORM_PIT = 6  # 出生地面正下方 80px 的坑：可下跳、回不来（陷阱）


def synthetic_map(map_id: str = SYNTHETIC_MAP_ID) -> StaticMap:
    """构造标准合成地图（同参数必得同一份几何，可做烘焙等值断言）。"""
    return StaticMap(
        map_id=map_id,
        bounds=SYNTHETIC_BOUNDS,
        platforms=(
            Platform(platform_id=PLATFORM_GROUND, x1=0.0, x2=320.0, y=400.0),
            Platform(platform_id=PLATFORM_BRIDGE, x1=320.0, x2=360.0, y=400.0),
            Platform(platform_id=PLATFORM_EAST, x1=360.0, x2=640.0, y=400.0),
            Platform(platform_id=PLATFORM_UPPER, x1=100.0, x2=220.0, y=330.0),
            Platform(platform_id=PLATFORM_LADDER_TOP, x1=400.0, x2=520.0, y=250.0),
            Platform(platform_id=PLATFORM_EAST_FAR, x1=680.0, x2=900.0, y=400.0),
            Platform(platform_id=PLATFORM_PIT, x1=100.0, x2=240.0, y=480.0),
        ),
        ladders=(Ladder(ladder_id=1, x=460.0, y_top=250.0, y_bottom=400.0),),
        portals=(Portal(portal_id=1, name="spawn", x=60.0, y=400.0),),
        spawn_x=60.0,
        spawn_y=400.0,
    )


__all__ = [
    "SYNTHETIC_MAP_ID",
    "SYNTHETIC_BOUNDS",
    "PLATFORM_GROUND",
    "PLATFORM_BRIDGE",
    "PLATFORM_EAST",
    "PLATFORM_UPPER",
    "PLATFORM_LADDER_TOP",
    "PLATFORM_EAST_FAR",
    "PLATFORM_PIT",
    "synthetic_map",
]
