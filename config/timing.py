"""时间与帧数常量唯一收口。

规矩（不要破）：
1. 任何模块禁止写裸数字（0.4 / 60 / 2.5 …），一律从这里取；
2. 单位必须写进名字：秒用 ``*_SEC``、毫秒用 ``*_MS``、帧用 ``*_FRAMES``；
3. 凡是以 60Hz 帧为准的时序，同时给出 ``_SEC`` 与 ``_FRAMES`` 两版，
   避免各处各自 ``round()`` 出不同的取整结果（回放对不齐的经典来源）。
"""

from __future__ import annotations

# --------------------------------------------------------------------------------------
# 基础帧率
# --------------------------------------------------------------------------------------

FRAME_HZ = 60
FRAME_DT_SEC = 1.0 / FRAME_HZ


def sec_to_frames(sec: float) -> int:
    """秒 → 帧（四舍五入到最近帧），非正数返回 0。"""
    if sec <= 0:
        return 0
    return int(round(sec * FRAME_HZ))


def frames_to_sec(frames: int) -> float:
    """帧 → 秒（精确换算，不做取整）。"""
    return frames / FRAME_HZ


# --------------------------------------------------------------------------------------
# 控制权 / 看门狗
# --------------------------------------------------------------------------------------

# Dashboard Controller 桥唯一持有的心跳租约：超时即视为 UI 已死，核心必须让权。
DASHBOARD_LEASE_GRACE_SEC = 2.5
DASHBOARD_LEASE_GRACE_FRAMES = sec_to_frames(DASHBOARD_LEASE_GRACE_SEC)  # 150

# 硬件安全壳看门狗：超过该时长没收到新指令就强制抬键。
WATCHDOG_TIMEOUT_SEC = 0.4
WATCHDOG_TIMEOUT_FRAMES = sec_to_frames(WATCHDOG_TIMEOUT_SEC)  # 24

# --------------------------------------------------------------------------------------
# 黑匣子
# --------------------------------------------------------------------------------------

# 60Hz 全量轨迹只在内存里滚动保留这么长的窗口，超窗降采样后落盘。
BLACKBOX_TRACE_WINDOW_SEC = 60.0
BLACKBOX_TRACE_WINDOW_FRAMES = sec_to_frames(BLACKBOX_TRACE_WINDOW_SEC)  # 3600

# --------------------------------------------------------------------------------------
# drop_down 三段下跳时序（顺序敏感，禁止调换）
# --------------------------------------------------------------------------------------

# 第一段：按住“下”键，让游戏侧进入下跳待判定状态。
DROP_PRESS_SEC = 0.10
DROP_PRESS_FRAMES = sec_to_frames(DROP_PRESS_SEC)  # 6

# 第二段：在“下”仍按住时点跳，跳跃键保持时长。
DROP_JUMP_MS = 60
DROP_JUMP_FRAMES = sec_to_frames(DROP_JUMP_MS / 1000.0)  # 4

# 第三段：跳起后继续按住“下”，保证穿越当前平台而非原地小跳。
DROP_POST_JUMP_SEC = 0.08
DROP_POST_JUMP_FRAMES = sec_to_frames(DROP_POST_JUMP_SEC)  # 5

# 空中锁定：本段时间内禁止再发任何跳跃类指令，防止连跳把下落轨迹打乱。
DROP_AIR_LOCK_SEC = 0.25
DROP_AIR_LOCK_FRAMES = sec_to_frames(DROP_AIR_LOCK_SEC)  # 15

# 一次完整 drop_down 动作的理论最短占用时长（供 FSM 计算 timeout 下限）。
DROP_TOTAL_SEC = DROP_PRESS_SEC + DROP_JUMP_MS / 1000.0 + DROP_POST_JUMP_SEC
DROP_TOTAL_FRAMES = DROP_PRESS_FRAMES + DROP_JUMP_FRAMES + DROP_POST_JUMP_FRAMES  # 15
